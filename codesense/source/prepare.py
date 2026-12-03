"""Optional source materialization, isolated from parsing and index algorithms."""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import time
from collections import Counter, deque
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from filelock import FileLock, Timeout

from codesense.source.discovery import discover_sources, has_local_content
from codesense.source.git import (
    GitClient,
    GitContext,
    GitContextMismatchError,
    GitResult,
    SubmoduleRef,
    TransportDeniedError,
    read_git_context,
    read_submodules,
    redact,
    resolve_submodule_url,
)
from codesense.source.models import (
    ModuleResult,
    SourceDiagnostic,
    SourceInventory,
    SourcePolicy,
    SourceProgress,
    SourceSpec,
)
from codesense.source.scope import SourceScope


def _missing(path: Path) -> bool:
    """Only an absent path or a truly empty real directory can be initialized."""
    if path.is_symlink():
        return False
    if not path.exists():
        return True
    if not path.is_dir():
        return False
    with os.scandir(path) as entries:
        return next(entries, None) is None


def _safe_target(root: Path, path: Path) -> bool:
    """Reject escapes and symlink ancestors before initializing source in place."""
    if not path.resolve().is_relative_to(root):
        return False
    return not any(
        parent.is_symlink()
        for parent in (path, *path.parents)
        if parent != root and parent.is_relative_to(root)
    )


def _timeout(deadline: float, policy: SourcePolicy) -> float:
    """Charge metadata, lock waiting and Git commands to one preparation budget."""
    left = min(deadline - time.monotonic(), policy.git_timeout)
    if left <= 0:
        raise subprocess.TimeoutExpired("source preparation", policy.prepare_timeout)
    return left


@dataclass(frozen=True)
class InitializationOutcome:
    started: bool
    result: GitResult | None = None
    error: Exception | None = None


def _initialize(
    root: Path, ref: SubmoduleRef, client: GitClient, policy: SourcePolicy, deadline: float
) -> InitializationOutcome:
    """Serialize writers and recheck emptiness after the potentially blocking lock."""
    started, result = False, None
    try:
        locks = Path(tempfile.gettempdir()) / "codesense-source-locks"
        if locks.is_symlink():
            raise ValueError("source lock directory must not be a symlink")
        locks.mkdir(mode=0o700, exist_ok=True)
        key = hashlib.sha256(os.fsencode(root)).hexdigest()
        target = root / ref.path
        with FileLock(locks / f"{key}.lock", timeout=max(0, deadline - time.monotonic())):
            for _ in range(policy.retries + 1):
                if not _safe_target(root, target):
                    raise ValueError("unsafe submodule path")
                if not _missing(target):
                    return InitializationOutcome(started, result)
                client.validate_submodule_transport(ref.url)
                timeout = _timeout(deadline, policy)
                started = True
                result = client.initialize_submodule(ref, timeout=timeout)
                if result.returncode == 0:
                    break
                message = result.stderr.decode(errors="replace").lower()
                if not any(
                    word in message
                    for word in ("resolve host", "connect", "timed out", "network", "rpc failed")
                ):
                    break
        return InitializationOutcome(started, result)
    except (OSError, ValueError, subprocess.SubprocessError, Timeout) as exc:
        return InitializationOutcome(started, result, exc)


def prepare_sources(
    root: Path,
    specs: Sequence[SourceSpec],
    *,
    policy: SourcePolicy,
    excluded_roots: Sequence[Path] = (),
    progress: SourceProgress | None = None,
    client: GitClient | None = None,
) -> SourceInventory:
    """Index local files first; enrich only known, selected, safely empty modules."""
    if not specs:
        raise ValueError("no source specs available; cannot index anything")
    root = root.resolve()
    client = client or GitClient()
    deadline = time.monotonic() + policy.prepare_timeout
    scope = SourceScope(root, specs, policy, excluded_roots=excluded_roots)
    diagnostics: list[SourceDiagnostic] = []
    modules: list[ModuleResult] = []
    contexts: dict[tuple[Path, Path | None], GitContext | None] = {}
    mismatches: dict[tuple[Path, Path | None], GitContextMismatchError] = {}
    known_refs: dict[Path, SubmoduleRef] = {}
    reported_mismatches: set[tuple[Path, Path | None]] = set()
    metadata_notes: dict[str, list[SourceDiagnostic]] = {}

    def emit(diagnostic: SourceDiagnostic) -> None:
        """Keep callback and persisted diagnostics on the same event stream."""
        diagnostics.append(diagnostic)
        if progress:
            progress(diagnostic)

    def context_for(path: Path) -> GitContext | None:
        """Optional metadata failures preserve the local source scan."""
        path = path.resolve()
        expected = path if path != root else None
        key = (path, expected)
        if key in mismatches:
            return None
        if key in contexts:
            return contexts[key]
        try:
            context = read_git_context(
                path, client=client, timeout=_timeout(deadline, policy), expected_worktree=expected
            )
            if context:
                scope.register_repository(context.worktree)
                for source in context.ignore_sources:
                    base = os.path.relpath(path / source.base, root)
                    scope.add_rule_source(
                        source,
                        base=base,
                        origin=f"{os.path.relpath(path, root)}:{source.path}",
                        repository=context.worktree,
                    )
            contexts[key] = context
            return context
        except GitContextMismatchError as exc:
            mismatches[key] = exc
            return None
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            emit(
                SourceDiagnostic(
                    os.path.relpath(path, root), "metadata", "git_metadata_failed", redact(str(exc))
                )
            )
            return None

    def references(context: GitContext | None) -> tuple[SubmoduleRef, ...]:
        """Read only declarations inside the requested project boundary."""
        if context is None:
            return ()
        try:
            refs, notes = read_submodules(
                root, context, client=client, timeout=_timeout(deadline, policy)
            )
            known_refs.update(((root / ref.path).resolve(), ref) for ref in refs)
            for note in notes:
                if note.code == "metadata_insufficient":
                    collected = metadata_notes.setdefault(note.path, [])
                    if note not in collected:
                        collected.append(note)
                elif (
                    note.code == "invalid_submodule_path"
                    or scope.traversal_decision(note.path).included
                ):
                    emit(note)
            return refs
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            emit(SourceDiagnostic("", "metadata", "git_metadata_failed", redact(str(exc))))
            return ()

    def metadata_message(path: str, message: str) -> str:
        """Consume root causes once, after the selected module's final facts are known."""
        notes = metadata_notes.pop(path, ())
        return "; ".join(dict.fromkeys((message, *(note.message for note in notes))))

    def report_mismatch(key: tuple[Path, Path | None], ref: SubmoduleRef | None) -> None:
        """Finalize only after module identity is known; callbacks are immutable events."""
        if key in reported_mismatches:
            return
        error = mismatches[key]
        relative = os.path.relpath(error.path, root)
        try:
            gap = not has_local_content(error.path)
        except OSError as exc:
            emit(SourceDiagnostic(relative, "discover", "read_failed", redact(str(exc)), True))
            gap = False
        emit(
            SourceDiagnostic(
                relative,
                "metadata",
                "blocked_local_state" if ref else "git_context_mismatch",
                metadata_message(relative, redact(str(error))),
                gap,
                ref.expected_commit if ref else "",
            )
        )
        reported_mismatches.add(key)

    context = context_for(root)
    initial_refs = references(context)
    if policy.submodules == "ignore":
        for note in scope.exclude_subtrees(
            tuple(ref.path for ref in initial_refs), reason="submodule_ignore", origin="policy"
        ):
            emit(note)
    inventory = discover_sources(root, specs, policy=policy, scope=scope, metadata=context_for)
    files = set(inventory.files)
    counts = Counter(dict(inventory.report.excluded_counts))
    for diagnostic in inventory.report.diagnostics:
        emit(diagnostic)
    if context is None and (root / ".gitmodules").is_file():
        emit(
            SourceDiagnostic(
                ".gitmodules",
                "metadata",
                "metadata_insufficient",
                "No usable Git index; local files are indexed without guessing module versions.",
            )
        )
    pending = deque((ref, 1) for ref in initial_refs)
    seen = set()
    fetched = 0
    while pending:
        ref, depth = pending.popleft()
        identity = (ref.parent, ref.local_path, ref.expected_commit)
        if identity in seen:
            continue
        seen.add(identity)
        target = root / ref.path
        status = "indexed_local"
        actual = ""
        dirty = False
        scan_new = False
        attempted = False
        selected = scope.traversal_decision(ref.path).included
        if policy.submodules == "ignore" or not selected:
            modules.append(
                ModuleResult(ref.path, "excluded", ref.expected_commit, url=redact(ref.url))
            )
            continue
        try:
            if not _safe_target(root, target):
                raise ValueError("unsafe submodule path")
            missing = _missing(target)
            if missing and policy.submodules == "fetch" and ref.url:
                try:
                    ref = replace(ref, url=resolve_submodule_url(ref.url, None))
                except ValueError as exc:
                    ref = replace(ref, url="")
                    metadata_notes.setdefault(ref.path, []).append(
                        SourceDiagnostic(
                            ref.path, "metadata", "metadata_insufficient", redact(str(exc))
                        )
                    )
            if missing:
                if policy.submodules == "local":
                    status = "missing_local"
                elif not ref.expected_commit or not ref.url:
                    status = "metadata_insufficient"
                else:
                    client.validate_submodule_transport(ref.url)
                    if depth > policy.max_depth or fetched >= policy.max_modules:
                        status = "preparation_limit"
                        outcome = None
                    else:
                        outcome = _initialize(root, ref, client, policy, deadline)
                    if outcome is not None:
                        attempted = outcome.started
                        fetched += int(attempted)
                        if outcome.error is not None:
                            raise outcome.error
                    result = outcome.result if outcome is not None else None
                    if outcome is None:
                        pass
                    elif result is None:
                        status = "indexed_local"  # Another writer populated it; never overwrite.
                        scan_new = True
                    elif result.returncode:
                        status = "fetch_failed"
                        stderr = redact(result.stderr.decode(errors="replace"))
                        code = (
                            "network_unreachable"
                            if any(
                                word in stderr.lower()
                                for word in ("resolve host", "connect", "network")
                            )
                            else "fetch_failed"
                        )
                        emit(
                            SourceDiagnostic(
                                ref.path,
                                "fetch",
                                code,
                                "Submodule fetch failed; rebuild after repair.",
                                True,
                                ref.expected_commit,
                                returncode=result.returncode,
                                stderr=stderr,
                            )
                        )
                    else:
                        status = "fetched"
                        scan_new = True
                if status in ("missing_local", "metadata_insufficient", "preparation_limit"):
                    emit(
                        SourceDiagnostic(
                            ref.path,
                            "prepare",
                            status,
                            metadata_message(
                                ref.path,
                                "Selected module is missing; existing source is still indexed.",
                            ),
                            True,
                            ref.expected_commit,
                        )
                    )
            if status in ("indexed_local", "fetched") and target.is_dir():
                child = context_for(target) if (target / ".git").exists() else None
                if child and child.worktree == target.resolve():
                    head = client.run(
                        target, ("rev-parse", "HEAD"), timeout=_timeout(deadline, policy)
                    )
                    actual = head.stdout.decode().strip() if head.returncode == 0 else ""
                    changed = client.run(
                        target,
                        ("status", "--porcelain", "--untracked-files=no"),
                        timeout=_timeout(deadline, policy),
                    )
                    dirty = bool(changed.stdout)
                    if depth < policy.max_depth:
                        pending.extend((nested, depth + 1) for nested in references(child))
                    else:
                        for nested in references(child):
                            if scope.traversal_decision(nested.path).included and _missing(
                                root / nested.path
                            ):
                                emit(
                                    SourceDiagnostic(
                                        nested.path,
                                        "prepare",
                                        "preparation_limit",
                                        metadata_message(
                                            nested.path, "Nested module preparation depth reached."
                                        ),
                                        True,
                                        nested.expected_commit,
                                    )
                                )
                elif (target / ".git").exists():
                    status = "blocked_local_state"
                    key = (target.resolve(), target.resolve())
                    if key in mismatches:
                        report_mismatch(key, ref)
                if status == "fetched" and actual != ref.expected_commit:
                    emit(
                        SourceDiagnostic(
                            ref.path,
                            "verify",
                            "commit_mismatch",
                            "Fetched HEAD differs from recorded pin; local content preserved.",
                            True,
                            ref.expected_commit,
                            actual,
                        )
                    )
                if scan_new:
                    additional = discover_sources(
                        root,
                        specs,
                        policy=policy,
                        scan_roots=(ref.path,),
                        scope=scope,
                        metadata=context_for,
                    )
                    files.update(additional.files)
                    counts.update(dict(additional.report.excluded_counts))
                    for diagnostic in additional.report.diagnostics:
                        emit(diagnostic)
                if status == "indexed_local" and ref.path in metadata_notes:
                    emit(
                        SourceDiagnostic(
                            ref.path,
                            "metadata",
                            "metadata_insufficient",
                            metadata_message(
                                ref.path, "Local source preserved; module metadata is incomplete."
                            ),
                            False,
                            ref.expected_commit,
                        )
                    )
        except TransportDeniedError as exc:
            status = "preparation_blocked"
            emit(
                SourceDiagnostic(
                    ref.path,
                    "prepare",
                    "transport_denied",
                    redact(str(exc)),
                    True,
                    ref.expected_commit,
                )
            )
        except (OSError, ValueError, subprocess.SubprocessError, Timeout) as exc:
            status = "fetch_failed" if attempted else "preparation_blocked"
            code = (
                "prepare_timeout"
                if isinstance(exc, (subprocess.TimeoutExpired, Timeout))
                else ("fetch_failed" if attempted else "preparation_blocked")
            )
            if isinstance(exc, OSError) and not isinstance(
                exc, (subprocess.SubprocessError, Timeout)
            ):
                code = "read_failed"
            emit(
                SourceDiagnostic(
                    ref.path,
                    "prepare",
                    code,
                    metadata_message(ref.path, redact(str(exc))),
                    True,
                    ref.expected_commit,
                )
            )
        modules.append(
            ModuleResult(ref.path, status, ref.expected_commit, actual, redact(ref.url), dirty)
        )
    for key in mismatches:
        if key not in reported_mismatches:
            ref = known_refs.get(key[0])
            if ref is None or scope.traversal_decision(ref.path).included:
                report_mismatch(key, ref)
    for path in tuple(metadata_notes):
        if scope.traversal_decision(path).included:
            ref = known_refs.get((root / path).resolve())
            try:
                gap = _missing(root / path)
            except OSError as exc:
                emit(SourceDiagnostic(path, "discover", "read_failed", redact(str(exc)), True))
                gap = False
            emit(
                SourceDiagnostic(
                    path,
                    "metadata",
                    "metadata_insufficient",
                    metadata_message(path, "Module metadata is incomplete."),
                    gap,
                    ref.expected_commit if ref else "",
                )
            )
    ordered = tuple(sorted(files, key=lambda file: (file.language, file.path)))
    report = replace(
        inventory.report,
        selected_files=len({file.path for file in ordered}),
        selected_by_language=tuple(sorted(Counter(f.language for f in ordered).items())),
        excluded_counts=tuple(sorted(counts.items())),
        rule_sources=tuple(scope.sources),
        modules=tuple(modules),
        diagnostics=tuple(diagnostics),
    )
    return SourceInventory(ordered, report)
