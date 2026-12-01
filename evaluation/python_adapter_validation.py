"""Read-only gold coverage and identity checks for existing Python snapshots."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from codesense.lang import ParserUnavailableError, adapter_versions
from codesense.lang.base import Declaration, ScanResult
from codesense.lang.paths import accepts_python_path
from codesense.lang.python import PythonLanguage
from evaluation.function_grounding import _python_spans


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    repo: str
    base_commit: str
    file: str = ""
    symbol: str = ""
    code: str = ""
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ValidationIdentity:
    benchmark_sha256: str
    codesense_revision: str
    codesense_dirty: bool
    parser_versions: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class SnapshotIdentity:
    repo: str
    base_commit: str
    head: str
    dirty: bool


@dataclass(frozen=True, slots=True)
class ValidationDiagnostic:
    repo: str
    base_commit: str
    file: str
    code: str
    span: tuple[int, int, int, int]
    message: str


@dataclass(frozen=True, slots=True)
class AdapterValidationResult:
    """Coverage evidence; passing gold coverage does not assert retrieval/model quality."""

    identity: ValidationIdentity
    checked_snapshots: int
    checked_files: int
    checked_symbols: int
    scanned_declarations: int
    snapshots: tuple[SnapshotIdentity, ...] = ()
    missing_symbols: tuple[ValidationIssue, ...] = ()
    owner_span_mismatches: tuple[ValidationIssue, ...] = ()
    failures: tuple[ValidationIssue, ...] = ()
    parse_diagnostics: tuple[ValidationDiagnostic, ...] = ()
    excluded_gold: tuple[ValidationIssue, ...] = ()

    @property
    def passed(self) -> bool:
        """Require actual positive coverage; source diagnostics remain visible separately."""
        return self.checked_files > 0 and not (
            self.missing_symbols or self.owner_span_mismatches or self.failures
        )


def _git_read(root: Path, *args: str) -> str:
    """Read local revision state; never fetch, clone, checkout, or execute project code."""
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=False
    )
    if result.returncode:
        raise ValueError(f"git {args}: rc={result.returncode}: {result.stderr.strip()}")
    return result.stdout.strip()


class _Validator:
    """Group inputs and scan each unique snapshot/file once."""

    def __init__(self, projects: Path) -> None:
        self.projects = projects.resolve()
        self.language = PythonLanguage()
        self.missing: list[ValidationIssue] = []
        self.mismatches: list[ValidationIssue] = []
        self.failures: list[ValidationIssue] = []
        self.excluded: list[ValidationIssue] = []
        self.diagnostics: list[ValidationDiagnostic] = []
        self.snapshots: list[SnapshotIdentity] = []
        self.checked_snapshots = self.checked_files = self.checked_symbols = 0
        self.scanned_declarations = 0

    def collect(self, records):
        """Merge repeated primary/trace/candidate locations without dropping input gold."""
        groups = defaultdict(lambda: defaultdict(set))
        for record in records:
            repo = str(record.get("repo") or "").strip()
            commit = str(record.get("base_commit") or "").strip().lower()
            if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not re.fullmatch(
                r"[0-9a-f]{40}", commit
            ):
                self.failures.append(
                    ValidationIssue(repo, commit, code="invalid_snapshot_identity")
                )
                continue
            for field in ("answer", "trace_answer", "candidate_answers"):
                for location in record.get(field, ()):
                    if not isinstance(location, Mapping):
                        continue
                    file = str(location.get("file") or "").replace("\\", "/")
                    if location.get("file_exist") is False:
                        self.excluded.append(
                            ValidationIssue(repo, commit, file, code="expected_absent")
                        )
                        continue
                    desired = groups[repo, commit][file]
                    for key, kind in (("functions", "function"), ("classes", "class")):
                        existence = location.get(
                            "function_exist" if kind == "function" else "class_exist"
                        )
                        for name in location.get(key, ()):
                            if not isinstance(name, str):
                                continue
                            if isinstance(existence, Mapping) and existence.get(name) is not True:
                                self.excluded.append(
                                    ValidationIssue(
                                        repo, commit, file, name, "expected_absent_or_unknown"
                                    )
                                )
                            else:
                                desired.add((kind, name.split("(", 1)[0].strip()))
        return groups

    def snapshot(self, repo, commit):
        """The directory's name is a lookup hint; only Git proves its identity."""
        root = self.projects / f"{repo.replace('/', '__')}__{commit}"
        if not root.is_dir() or root.is_symlink():
            self.failures.append(ValidationIssue(repo, commit, code="snapshot_missing"))
            return None
        try:
            head = _git_read(root, "rev-parse", "HEAD")
            dirty = bool(_git_read(root, "status", "--porcelain", "--untracked-files=all"))
        except (ValueError, OSError) as error:
            self.failures.append(
                ValidationIssue(repo, commit, code="git_failed", detail=str(error))
            )
            return None
        self.snapshots.append(SnapshotIdentity(repo, commit, head, dirty))
        if head != commit or dirty:
            self.failures.append(
                ValidationIssue(
                    repo,
                    commit,
                    code="wrong_commit" if head != commit else "dirty_snapshot",
                    detail=head,
                )
            )
            return None
        self.checked_snapshots += 1
        return root

    def check_file(self, repo, commit, root, file, desired):
        """Compare exact lexical names, owners and independent AST spans on complete source."""
        relative = PurePosixPath(file)
        path = (root / file).resolve()
        if relative.is_absolute() or ".." in relative.parts or not path.is_relative_to(root):
            self.failures.append(ValidationIssue(repo, commit, file, code="unsafe_path"))
            return
        if not path.is_file():
            self.failures.append(ValidationIssue(repo, commit, file, code="file_missing"))
            return
        if not accepts_python_path(file):
            self.failures.append(ValidationIssue(repo, commit, file, code="source_policy_conflict"))
            return
        try:
            source = path.read_text(encoding="utf-8")
            scan = self.language.scan_file(source, path=file)
        except (OSError, UnicodeError, ParserUnavailableError) as error:
            self.failures.append(
                ValidationIssue(repo, commit, file, code="scan_failed", detail=str(error))
            )
            return
        self.checked_files += 1
        self.scanned_declarations += len(scan.declarations)
        for diagnostic in scan.diagnostics.items:
            span = diagnostic.span
            self.diagnostics.append(
                ValidationDiagnostic(
                    repo,
                    commit,
                    file,
                    diagnostic.code,
                    (span.line, span.column, span.end_line, span.end_column),
                    diagnostic.message,
                )
            )
        oracle = None
        if not scan.diagnostics.items:
            try:
                oracle = _python_spans(source)
            except SyntaxError as error:
                self.failures.append(
                    ValidationIssue(
                        repo, commit, file, code="ast_oracle_unavailable", detail=str(error)
                    )
                )
        self.check_symbols(repo, commit, file, scan, desired, oracle)

    def check_symbols(self, repo, commit, file, scan: ScanResult, desired, oracle):
        """A same-named method in a different owner cannot satisfy a gold location."""
        names = defaultdict(list)
        for declaration in scan.declarations:
            kind = (
                "class"
                if declaration.kind == "class"
                else ("function" if declaration.kind in {"method", "function"} else "")
            )
            names[kind, declaration.qualified_name].append(declaration)
        for kind, name in sorted(desired):
            self.checked_symbols += 1
            matches = names.get((kind, name), ())
            if not matches:
                self.missing.append(ValidationIssue(repo, commit, file, name, "missing_symbol"))
            for declaration in matches:
                expected_owner = name.rpartition(".")[0]
                if declaration.container != expected_owner:
                    self.mismatches.append(
                        ValidationIssue(
                            repo,
                            commit,
                            file,
                            name,
                            "owner_mismatch",
                            f"expected {expected_owner!r}; got {declaration.container!r}",
                        )
                    )
                if oracle is not None and not _span_matches(declaration, kind, name, oracle):
                    self.mismatches.append(
                        ValidationIssue(repo, commit, file, name, "span_mismatch")
                    )


def _span_matches(declaration: Declaration, kind, name, oracle) -> bool:
    """Use the same AST oracle as FunctionGrounder without gating core scanning on AST."""
    definition = declaration.definition_span
    if definition is None:
        return False
    if kind == "class":
        return any(span.name == name and span.line == definition.line for span in oracle.classes)
    return any(
        span.name == name
        and span.end_line == declaration.end_line
        and declaration.line <= span.line <= definition.line <= span.end_line
        for span in oracle.callables
    )


def validate_python_benchmark(benchmark: Path, projects_dir: Path) -> AdapterValidationResult:
    """Validate existing pinned snapshots offline, returning reproducible development evidence."""
    raw = benchmark.read_bytes()
    records = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
    if any(not isinstance(record, dict) for record in records):
        raise ValueError("benchmark records must be JSON objects")
    validator = _Validator(projects_dir)
    for (repo, commit), files in validator.collect(records).items():
        root = validator.snapshot(repo, commit)
        if root is not None:
            for file, desired in sorted(files.items()):
                validator.check_file(repo, commit, root, file, desired)
    code_root = Path(__file__).resolve().parents[1]
    try:
        revision = _git_read(code_root, "rev-parse", "HEAD")
        dirty = bool(_git_read(code_root, "status", "--porcelain", "--untracked-files=all"))
    except (ValueError, OSError):
        revision, dirty = "unknown", True
    identity = ValidationIdentity(
        hashlib.sha256(raw).hexdigest(), revision, dirty, adapter_versions(("python",))
    )
    return AdapterValidationResult(
        identity,
        validator.checked_snapshots,
        validator.checked_files,
        validator.checked_symbols,
        validator.scanned_declarations,
        tuple(validator.snapshots),
        tuple(validator.missing),
        tuple(validator.mismatches),
        tuple(validator.failures),
        tuple(validator.diagnostics),
        tuple(validator.excluded),
    )
