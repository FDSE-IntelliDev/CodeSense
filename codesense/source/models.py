"""Immutable source-policy inputs and range diagnostics."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class SourcePolicy:
    """Runtime options, passed from the caller rather than project configuration."""

    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    submodules: Literal["fetch", "local", "ignore"] = "fetch"
    prepare_timeout: float = 120.0
    git_timeout: float = 30.0
    max_depth: int = 8
    max_modules: int = 64
    retries: int = 1

    def __post_init__(self) -> None:
        """Reject invalid budgets at the caller boundary, before any side effect."""
        if self.submodules not in ("fetch", "local", "ignore"):
            raise ValueError("submodules must be fetch, local, or ignore")
        for name in ("prepare_timeout", "git_timeout"):
            value = getattr(self, name)
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be finite and positive")
        for name in ("max_depth", "max_modules", "retries"):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or value < (0 if name == "retries" else 1)
            ):
                raise ValueError(f"invalid {name}")


@dataclass(frozen=True)
class SourceRules:
    directories: tuple[str, ...] = ()
    files: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class SourceSpec:
    name: str
    file_globs: tuple[str, ...]
    rules: SourceRules
    legacy_accepts: Callable[[str], bool] | None = None


@dataclass(frozen=True)
class SourceFile:
    path: str
    language: str


@dataclass(frozen=True)
class SourceDiagnostic:
    path: str
    stage: str
    code: str
    message: str
    is_gap: bool = False
    expected_commit: str = ""
    actual_commit: str = ""
    returncode: int | None = None
    stderr: str = ""


@dataclass(frozen=True)
class ModuleResult:
    path: str
    status: str
    expected_commit: str = ""
    actual_commit: str = ""
    url: str = ""
    dirty: bool = False


@dataclass(frozen=True)
class RuleSource:
    path: str
    base: str
    lines: tuple[str, ...]


@dataclass(frozen=True)
class SourceReport:
    policy_version: str = "source-scope:2"
    selected_files: int = 0
    selected_by_language: tuple[tuple[str, int], ...] = ()
    excluded_counts: tuple[tuple[str, int], ...] = ()
    rule_sources: tuple[RuleSource, ...] = ()
    modules: tuple[ModuleResult, ...] = ()
    diagnostics: tuple[SourceDiagnostic, ...] = ()


@dataclass(frozen=True)
class SourceInventory:
    files: tuple[SourceFile, ...]
    report: SourceReport


@dataclass(frozen=True)
class SourceDecision:
    included: bool
    traverse: bool
    reason: str = "selected"
    origin: str = ""
    pattern: str = ""


SourceProgress = Callable[[SourceDiagnostic], None]
