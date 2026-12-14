"""Recover Python declaration identities without executing project code."""

from __future__ import annotations

import ast
import json
import re
import subprocess
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal

CALLABLE_KINDS = frozenset({"function", "method", "constructor"})
CLASS_KINDS = frozenset({"class"})
_DECLARATIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


class RevisionMismatchError(ValueError):
    """The selected source cannot prove the requested revision."""


@dataclass(frozen=True, slots=True)
class ResolvedHitBatch:
    hits: tuple[dict[str, object], ...]
    stats: dict[str, int]


@dataclass(frozen=True, slots=True)
class _FileDeclIndex:
    by_def_line: dict[tuple[int, str, str], tuple[str, ...]]
    by_decorator_line: dict[tuple[int, str, str], tuple[str, ...]]


def _normalize_rel_path(file: str) -> str | None:
    path = PurePosixPath(file.replace("\\", "/"))
    if (
        not path.parts
        or path.is_absolute()
        or PureWindowsPath(file).drive
        or ".." in path.parts
        or "\x00" in file
    ):
        return None
    return path.as_posix()


def _build_file_index(source: str | bytes) -> _FileDeclIndex:
    """Index only headers, retaining all matches so ambiguity stays explicit."""
    defs = defaultdict(list)
    decorators = defaultdict(list)

    def visit(node, prefix):
        if isinstance(node, _DECLARATIONS):
            group = "class" if isinstance(node, ast.ClassDef) else "callable"
            full = prefix + node.name
            defs[node.lineno, node.name, group].append(full)
            if node.decorator_list:
                for line in range(min(d.lineno for d in node.decorator_list), node.lineno):
                    decorators[line, node.name, group].append(full)
            prefix = full + "."
        for child in ast.iter_child_nodes(node):
            visit(child, prefix)

    visit(ast.parse(source), "")
    return _FileDeclIndex(
        {k: tuple(v) for k, v in defs.items()}, {k: tuple(v) for k, v in decorators.items()}
    )


class PythonHitIdentityResolver:
    """One immutable revision per resolver. Snapshot callers may verify at preparation."""

    def __init__(
        self,
        repo_root: Path,
        *,
        expected_commit: str | None = None,
        source_mode: Literal["git_blob", "git_worktree", "verified_snapshot"] = "git_blob",
        snapshot_manifest: Path | None = None,
        verify_on_init: bool = False,
    ):
        self.root = repo_root.resolve()
        self.commit = (expected_commit or "").lower()
        self.mode = source_mode
        self.manifest = snapshot_manifest
        self._verified = False
        self._cache: dict[str, _FileDeclIndex | str] = {}
        if verify_on_init:
            self.verify_source()

    def _git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args], stderr=subprocess.PIPE)

    def verify_source(self) -> None:
        """Pin Git reads to the commit object even when HEAD or the worktree moves."""
        if self._verified:
            return
        try:
            if not self.root.is_dir():
                raise ValueError("missing source directory")
            if self.mode == "verified_snapshot":
                if self.manifest is not None:
                    data = json.loads(self.manifest.read_bytes())
                    if (
                        data.get("state") != "ready"
                        or data.get("base_commit", "").lower() != self.commit
                        or ("root" in data and Path(data["root"]).resolve() != self.root)
                        or data.get("source_scope", "aligned") != "aligned"
                    ):
                        raise ValueError("snapshot manifest mismatch")
            elif self.mode in ("git_blob", "git_worktree"):
                if (
                    Path(self._git("rev-parse", "--show-toplevel").decode().strip()).resolve()
                    != self.root
                ):
                    raise ValueError("not an independent checkout")
                self.commit = self.commit or self._git("rev-parse", "HEAD").decode().strip()
                if (
                    not re.fullmatch("[a-f0-9]{40}|[a-f0-9]{64}", self.commit)
                    or self._git("cat-file", "-t", self.commit).strip() != b"commit"
                ):
                    raise ValueError("invalid commit")
                if self.mode == "git_worktree" and (
                    self._git("rev-parse", "HEAD").decode().strip() != self.commit
                    or any(
                        not row.startswith(b"?? .codegraph/")
                        for row in self._git(
                            "status", "--porcelain", "--untracked-files=all"
                        ).splitlines()
                    )
                ):
                    raise ValueError("dirty or mismatched worktree")
            else:
                raise ValueError("unknown source mode")
        except (ValueError, OSError, subprocess.CalledProcessError) as exc:
            raise RevisionMismatchError(f"{self.root} @ {self.commit}: {exc}") from exc
        self._verified = True

    def _index(self, path):
        if path not in self._cache:
            self.verify_source()
            try:
                if self.mode == "git_blob":
                    source = self._git("cat-file", "blob", f"{self.commit}:{path}")
                else:
                    source = (self.root / path).read_bytes()
                self._cache[path] = _build_file_index(source)
            except (OSError, subprocess.CalledProcessError):
                self._cache[path] = "missing_file"
            except (SyntaxError, ValueError, RecursionError):
                self._cache[path] = "parse_error"
        return self._cache[path]

    def _lookup_declaration(self, path, line, name, kind):
        if self.mode != "git_blob":
            try:
                if not (self.root / path).resolve().is_relative_to(self.root):
                    return "invalid_path", None
            except (OSError, RuntimeError):
                return "invalid_path", None
        index = self._index(path)
        if isinstance(index, str):
            return index, None
        key = (line, name, "class" if kind in CLASS_KINDS else "callable")
        for method, table in (
            ("ast_definition_line", index.by_def_line),
            ("ast_decorator_line", index.by_decorator_line),
        ):
            matches = table.get(key, ())
            if matches:
                return (method, matches[0]) if len(matches) == 1 else ("ambiguous", None)
        return "unresolved", None

    def resolve_hits(self, hits: Sequence[Mapping[str, object]]) -> ResolvedHitBatch:
        """Preserve order and original names. Only AST matches verify source."""
        return resolve_hit_identities(hits, lambda: self)


def _identity(hit, name, get_resolver):
    file = str(hit.get("file") or "")
    kind = hit.get("kind")
    if not file.lower().endswith(".py") or kind not in CALLABLE_KINDS | CLASS_KINDS:
        return "skipped_kind_or_language", None
    if hit.get("qualified_name") or "." in name:
        return "existing_qualified_name", hit.get("qualified_name") or name
    if hit.get("container") and name:
        return "existing_container", f"{hit['container']}.{name}"
    path = _normalize_rel_path(file)
    if path is None:
        return "invalid_path", None
    line = hit.get("line")
    if type(line) is not int or line < 1:
        return "no_line", None
    return get_resolver()._lookup_declaration(path, line, name, kind)


def resolve_hit_identities(
    hits: Sequence[Mapping[str, object]],
    get_resolver: Callable[[], PythonHitIdentityResolver],
) -> ResolvedHitBatch:
    """Delay checkout discovery until the first hit requiring AST verification."""
    rows = []
    counts = Counter(resolved_count=0)
    for original in hits:
        hit = dict(original)
        name = str(hit.get("name") or "")
        method, full = _identity(hit, name, get_resolver)
        verified = method.startswith("ast_")
        counts[method] += 1
        if full:
            counts["resolved_count"] += 1
            hit["qualified_name"] = full
            if verified:
                hit["container"] = full.rpartition(".")[0]
        hit["identity_resolution"] = dict(
            method=method,
            original_name=name,
            resolved_name=full,
            resolved=bool(full),
            source_verified=verified,
        )
        rows.append(hit)
    return ResolvedHitBatch(tuple(rows), dict(counts))
