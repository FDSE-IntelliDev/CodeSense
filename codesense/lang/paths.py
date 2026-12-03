"""Shared path classification for Python discovery and evaluation."""

from __future__ import annotations

from pathlib import PurePosixPath

__all__ = ["accepts_python_path", "is_test_source"]

_TEST_DIRS = {"test", "tests"}
_PYTHON_IGNORED_DIRS = {
    ".eggs",
    ".mypy_cache",
    ".nox",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".venv",
    "__pycache__",
    "_vendor",
    "build",
    "dist",
    "site-packages",
    "vendor",
    "vendored",
    "venv",
}


def is_test_source(path: str) -> bool:
    """Classify Python tests and preserve the Java scoring convention."""
    normalized = path.strip().replace("\\", "/").removeprefix("./")
    file = PurePosixPath(normalized)
    if file.suffix == ".py":
        name = file.name
        return (
            name.startswith("test_")
            or name.endswith("_test.py")
            or name in {"test.py", "conftest.py"}
            or any(part in _TEST_DIRS for part in file.parts[:-1])
        )
    # Historically the scoring classifier also handled mixed-case Java paths.
    lowered = normalized.lower()
    parts = lowered.split("/")
    return (
        any(part in _TEST_DIRS for part in parts[:-1])
        or "/src/test/" in f"/{lowered}/"
        or parts[-1].endswith("test.java")
    )


def accepts_python_path(path: str) -> bool:
    """Accept a Python production file based on its repository-relative path."""
    relative = PurePosixPath(path)
    return (
        relative.suffix == ".py"
        and not is_test_source(path)
        and not _PYTHON_IGNORED_DIRS.intersection(relative.parts[:-1])
    )


def python_source_rules():
    """Index-only declarations; evaluation keeps the legacy classifiers above."""
    from codesense.source.models import SourceRules

    return SourceRules(files=("test_*.py", "*_test.py", "test.py", "conftest.py"))
