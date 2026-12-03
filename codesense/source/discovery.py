"""One filesystem traversal feeds every active language, without network access."""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from collections import Counter
from collections.abc import Callable, Sequence
from functools import lru_cache
from pathlib import Path

from codesense.source.models import (
    SourceDiagnostic,
    SourceFile,
    SourceInventory,
    SourcePolicy,
    SourceReport,
    SourceRules,
    SourceSpec,
)
from codesense.source.scope import SourceScope


def source_spec(language: object) -> SourceSpec:
    """Use optional declarative path rules, retaining opaque legacy predicates."""
    rules = getattr(language, "source_rules", None)
    legacy = None
    if rules is None:
        directories, fragments = [], []
        for part in language.skip_parts:
            if re.fullmatch(r"/[^/*?\[\]\\]+/", part):
                directories.append(part.strip("/"))
            else:
                fragments.append(part)
        rules = SourceRules(directories=tuple(directories))
        predicate = getattr(language, "accepts_path", None)
        if predicate or fragments:

            def legacy(path: str) -> bool:
                return not any(part in f"/{path}" for part in fragments) and (
                    predicate is None or predicate(path)
                )

    return SourceSpec(language.name, language.file_globs, rules, legacy)


def matches_glob(path: str, pattern: str) -> bool:
    """Match rglob's implicit recursive prefix while preserving slash boundaries."""
    if "/" not in pattern:
        return fnmatch.fnmatchcase(path.rsplit("/", 1)[-1], pattern)
    parts = path.split("/")
    patterns = ("**", *pattern.split("/"))

    @lru_cache(None)
    def match(i: int, j: int) -> bool:
        if j == len(patterns):
            return i == len(parts)
        if patterns[j] == "**":
            return match(i, j + 1) or (i < len(parts) and match(i + 1, j))
        return i < len(parts) and fnmatch.fnmatchcase(parts[i], patterns[j]) and match(i + 1, j + 1)

    return match(0, 0)


def has_local_content(path: Path) -> bool:
    """Inspect only the directory itself; unreadable is not synonymous with empty."""
    with os.scandir(path) as entries:
        return any(entry.name != ".git" for entry in entries)


def discover_sources(
    root: Path,
    specs: Sequence[SourceSpec],
    *,
    policy: SourcePolicy,
    excluded_roots: Sequence[Path] = (),
    scan_roots: Sequence[str] = ("",),
    scope: SourceScope | None = None,
    metadata: Callable[[Path], object] | None = None,
) -> SourceInventory:
    """Collect selected files; traversal-only directories never contribute ignore rules."""
    if not specs:
        raise ValueError("no source specs available; cannot index anything")
    root = root.resolve()
    bootstrap_diagnostics = []
    created_scope = scope is None
    scope = scope or SourceScope(root, specs, policy, excluded_roots=excluded_roots)

    def seed_metadata(directory: Path) -> None:
        """Apply repository-local exclusions before scanning that repository's files."""
        if metadata is not None:
            metadata(directory)
            return
        from codesense.source.git import GitClient, GitContextMismatchError, read_git_context

        try:
            context = read_git_context(
                directory,
                client=GitClient(),
                timeout=policy.git_timeout,
                expected_worktree=directory if directory != root else None,
            )
            if context:
                scope.register_repository(context.worktree)
                for source in context.ignore_sources:
                    scope.add_rule_source(
                        source,
                        base=os.path.relpath(directory / source.base, root),
                        origin=f"{directory.relative_to(root).as_posix()}:{source.path}",
                        repository=context.worktree,
                    )
        except GitContextMismatchError as exc:
            try:
                gap = not has_local_content(directory)
            except OSError as read_error:
                bootstrap_diagnostics.append(
                    SourceDiagnostic(
                        directory.relative_to(root).as_posix(),
                        "discover",
                        "read_failed",
                        str(read_error),
                        True,
                    )
                )
                gap = False
            bootstrap_diagnostics.append(
                SourceDiagnostic(
                    directory.relative_to(root).as_posix(),
                    "metadata",
                    "git_context_mismatch",
                    str(exc),
                    gap,
                )
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            bootstrap_diagnostics.append(
                SourceDiagnostic(
                    directory.relative_to(root).as_posix(),
                    "metadata",
                    "git_metadata_failed",
                    str(exc),
                )
            )

    if created_scope:
        seed_metadata(root)
    files: set[SourceFile] = set()
    counts: Counter[str] = Counter()
    diagnostics: list[SourceDiagnostic] = bootstrap_diagnostics

    def walk(relative: str) -> None:
        directory = root / relative
        decision = scope.traversal_decision(relative)
        if not decision.traverse:
            counts[f"directory:{decision.reason}"] += 1
            return
        if decision.included and relative and (directory / ".git").exists():
            seed_metadata(directory)
        # A corridor is not selected: its own rules cannot broaden adjacent branches.
        ignore = directory / ".gitignore"
        if decision.included and ignore.is_file() and not ignore.is_symlink():
            try:
                scope.add_ignore(
                    relative,
                    ignore.read_text(encoding="utf-8").splitlines(),
                    origin=ignore.relative_to(root).as_posix(),
                )
            except (OSError, UnicodeError, ValueError) as exc:
                diagnostics.append(
                    SourceDiagnostic(relative, "scope", "ignore_read_failed", str(exc), True)
                )
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    child = f"{relative}/{entry.name}".lstrip("/")
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            walk(child)
                        elif entry.is_file():
                            select_file(child)
                    except (OSError, RuntimeError) as exc:
                        diagnostics.append(
                            SourceDiagnostic(child, "discover", "read_failed", str(exc), True)
                        )
        except OSError as exc:
            diagnostics.append(
                SourceDiagnostic(relative, "discover", "read_failed", str(exc), True)
            )

    def select_file(child: str) -> None:
        """A bad entry cannot abort enumeration of the directory's remaining siblings."""
        claimed = False
        for spec in specs:
            if not any(matches_glob(child, glob) for glob in spec.file_globs):
                continue
            claimed = True
            decision = scope.decide(child, is_dir=False, language=spec.name)
            if decision.included:
                files.add(SourceFile(child, spec.name))
            else:
                counts[f"file:{decision.reason}"] += 1
        if not claimed:
            decision = scope.decide_project(child, is_dir=False)
            reason = "unsupported_language" if decision.included else decision.reason
            counts[f"file:{reason}"] += 1

    for relative in scan_roots:
        walk(relative)
    languages = Counter(file.language for file in files)
    return SourceInventory(
        tuple(sorted(files, key=lambda f: (f.language, f.path))),
        SourceReport(
            selected_files=len({file.path for file in files}),
            selected_by_language=tuple(sorted(languages.items())),
            excluded_counts=tuple(sorted(counts.items())),
            rule_sources=tuple(scope.sources),
            diagnostics=tuple(diagnostics),
        ),
    )
