"""Annotate whether answer files and functions exist in the pinned revision.

Trace answers come from the fix diff and the agent's final message, so they
reference symbols the fix *adds* -- e.g. ``unquote`` -- which are absent from
the ``base_commit`` tree the benchmark is retrieved against. Such phantom
functions can never be hit, so counting them in ``function_recall`` unfairly
caps the metric. This module preserves the mined answer and records existence
separately so evaluation can exclude impossible gold without losing provenance.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from codesense.lang.java.scanner import JavaDeclarationScanner

__all__ = [
    "clean_record",
    "declared_functions",
    "normalize_function_name",
]

#: Answer fields whose files and ``functions`` are annotated.
_ANSWER_FIELDS = ("answer", "trace_answer", "candidate_answers")
#: Declaration kinds that count as a callable a query could name.
_CALLABLE_KINDS = frozenset({"method", "constructor"})


def normalize_function_name(value: object) -> str:
    """Reduce a function reference to its simple name.

    Mirrors ``scripts/evaluation.py::_function_name`` so cleaned answers and
    scored hits compare on the same key: drop parameters, then any qualifier.
    """
    return str(value or "").strip().split("(", 1)[0].rsplit(".", 1)[-1]


def declared_functions(source_text: str) -> set[str]:
    """Normalized names of methods and constructors declared in one Java file."""
    return _declared_symbols(source_text)[0]


def _declared_symbols(source_text: str) -> tuple[set[str], set[str]]:
    """Collect callable and uniquely named class declarations in one scan."""
    declarations = JavaDeclarationScanner.for_java().scan(source_text).declarations
    functions = {
        normalize_function_name(item.name)
        for item in declarations
        if item.kind in _CALLABLE_KINDS and item.name
    }
    counts = Counter(item.name for item in declarations if item.kind == "class" and item.name)
    return functions, {name for name, count in counts.items() if count == 1}


def clean_record(record: Mapping[str, object], repo_root: Path) -> dict[str, object]:
    """Return a copy annotated with per-file and per-function existence.

    Original file paths and function lists remain untouched. ``file_exist`` is
    false unless the path names a file in ``repo_root``; ``function_exist`` maps
    each original function spelling to whether the Java scanner found its
    normalized callable name in that file.
    """
    cleaned = dict(record)
    for field_name in _ANSWER_FIELDS:
        locations = cleaned.get(field_name)
        if not isinstance(locations, list):
            continue
        cleaned[field_name] = [_clean_location(loc, repo_root) for loc in locations]
    return cleaned


def _clean_location(location: object, repo_root: Path) -> object:
    if not isinstance(location, Mapping):
        return location
    file = str(location.get("file") or "")
    functions = location.get("functions")
    function_values = functions if isinstance(functions, list) else []
    classes = location.get("classes")
    class_values = classes if isinstance(classes, list) else []
    path = repo_root / file
    file_exists = bool(file) and path.is_file()
    source = _read_source(path) if file_exists else None
    declared_functions, declared_classes = (
        _safe_declared_symbols(source) if source else (set(), set())
    )
    return {
        **dict(location),
        "file_exist": file_exists,
        "function_exist": {
            str(function): normalize_function_name(function) in declared_functions
            for function in function_values
        },
        "class_exist": {str(name): str(name) in declared_classes for name in class_values},
    }


def _safe_declared_symbols(source: str) -> tuple[set[str], set[str]]:
    """Treat one scanner failure as unknown symbols for this file."""
    try:
        return _declared_symbols(source)
    except Exception:  # noqa: BLE001 -- one malformed file must not stop mining
        return set(), set()


def _read_source(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
