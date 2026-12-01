"""Map trace read ranges to source declarations in a checked-out revision."""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from codesense.lang.java.scanner import JavaDeclarationScanner
from evaluation.answer_cleaning import normalize_function_name

__all__ = ["FunctionGrounder"]

_CALLABLE_KINDS = frozenset({"method", "constructor"})


@dataclass(frozen=True, slots=True)
class _CallableSpan:
    name: str
    line: int
    end_line: int


@dataclass(frozen=True, slots=True)
class _ClassSpan:
    name: str
    line: int


@dataclass(frozen=True, slots=True)
class _FileSpans:
    callables: tuple[_CallableSpan, ...]
    classes: tuple[_ClassSpan, ...]
    lines: tuple[str, ...] = ()


class FunctionGrounder:
    """Resolve precise source ranges against declarations in the base revision."""

    def __init__(
        self,
        repo_root: Path,
        scanner: JavaDeclarationScanner | None = None,
        *,
        language: str = "java",
    ) -> None:
        self._repo_root = repo_root.resolve()
        self.language = language.lower()
        self._scanner = (
            (scanner or JavaDeclarationScanner.for_java()) if self.language == "java" else None
        )
        self._cache: dict[Path, _FileSpans] = {}

    def functions_in_range(self, file: str, start_line: int, end_line: int) -> tuple[str, ...]:
        """Return callables intersecting an inclusive source range."""
        matched = [
            span
            for span in self._file_spans(file).callables
            if span.line <= end_line and span.end_line >= start_line
        ]
        if start_line == end_line and matched:
            smallest = min(span.end_line - span.line for span in matched)
            matched = [span for span in matched if span.end_line - span.line == smallest]
        names = tuple(dict.fromkeys(span.name for span in matched))
        return self.existing_functions(file, names) if self.language == "python" else names

    def existing_functions(self, file: str, functions: Iterable[str]) -> tuple[str, ...]:
        """Verify requested function names against the file's baseline declarations."""
        spans = self._file_spans(file).callables
        if self.language == "python":
            return _python_names((span.name for span in spans), functions)
        # Java is the default and matches declarations by simple name.
        declared = {span.name for span in spans}
        normalized = (normalize_function_name(function) for function in functions)
        return tuple(dict.fromkeys(name for name in normalized if name in declared))

    def classes_in_range(self, file: str, start_line: int, end_line: int) -> tuple[str, ...]:
        """Return unambiguous classes whose declaration line is in this read."""
        spans = self._file_spans(file).classes
        counts = Counter(span.name for span in spans)
        return tuple(
            dict.fromkeys(
                span.name
                for span in spans
                if start_line <= span.line <= end_line and counts[span.name] == 1
            )
        )

    def existing_classes(self, file: str, classes: Iterable[str]) -> tuple[str, ...]:
        """Keep requested simple class names that identify one declaration."""
        spans = self._file_spans(file).classes
        if self.language == "python":
            return _python_names((span.name for span in spans), classes)
        counts = Counter(span.name for span in spans)
        return tuple(dict.fromkeys(name for name in classes if counts.get(name) == 1))

    def file_exists(self, file: str) -> bool:
        """Check whether the answer path exists inside the pinned worktree."""
        path = (self._repo_root / file).resolve()
        return path.is_relative_to(self._repo_root) and path.is_file()

    def declared_names(self, file: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Return the callable and class names that can be verified in this file."""
        spans = self._file_spans(file)
        return (
            self.existing_functions(file, (span.name for span in spans.callables)),
            self.existing_classes(file, (span.name for span in spans.classes)),
        )

    def matches_lines(self, file: str, start: int, lines: tuple[str, ...]) -> bool:
        """Check that recorded source text still maps to the same base lines."""
        return (
            bool(lines)
            and self._file_spans(file).lines[start - 1 : start - 1 + len(lines)] == lines
        )

    def source_lines(self, file: str) -> tuple[str, ...]:
        """Return cached baseline lines for validating concatenated read output."""
        return self._file_spans(file).lines

    def _file_spans(self, file: str) -> _FileSpans:
        path = (self._repo_root / file).resolve()
        suffix = {"java": ".java", "python": ".py"}.get(self.language)
        if not path.is_relative_to(self._repo_root) or path.suffix != suffix:
            return _FileSpans((), ())
        if path in self._cache:
            return self._cache[path]
        try:
            source = path.read_text(encoding="utf-8")
            spans = _python_spans(source) if self._scanner is None else self._java_spans(source)
        except Exception:  # noqa: BLE001 -- one bad trace file must degrade to file-level
            spans = _FileSpans((), ())
        self._cache[path] = spans
        return spans

    def _java_spans(self, source: str) -> _FileSpans:
        assert self._scanner is not None
        declarations = self._scanner.scan(source).declarations
        callables = tuple(
            sorted(
                (
                    _CallableSpan(item.name, item.line, item.end_line)
                    for item in declarations
                    if item.kind in _CALLABLE_KINDS and item.name
                ),
                key=lambda span: (span.line, span.end_line, span.name),
            )
        )
        classes = tuple(
            _ClassSpan(item.name, item.line)
            for item in declarations
            if item.kind == "class" and item.name
        )
        return _FileSpans(callables, classes, tuple(source.splitlines()))


def _python_spans(source: str) -> _FileSpans:
    """Walk declarations in source order and keep the lexical owner of each name."""
    callables: list[_CallableSpan] = []
    classes: list[_ClassSpan] = []

    def visit(node: ast.AST, prefix: str) -> None:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            name = prefix + node.name
            if isinstance(node, ast.ClassDef):
                classes.append(_ClassSpan(name, node.lineno))
            else:
                line = min((item.lineno for item in node.decorator_list), default=node.lineno)
                callables.append(_CallableSpan(name, line, node.end_lineno or node.lineno))
            prefix = name + "."
        for child in ast.iter_child_nodes(node):
            visit(child, prefix)

    visit(ast.parse(source), "")
    return _FileSpans(tuple(callables), tuple(classes), tuple(source.splitlines()))


def _python_names(declarations: Iterable[str], requested: Iterable[str]) -> tuple[str, ...]:
    """Resolve exact qualified names and unambiguous simple names."""
    counts = Counter(declarations)
    simple = {}
    for name, count in counts.items():
        tail = name.rsplit(".", 1)[-1]
        simple[tail] = name if count == 1 and tail not in simple else None
    found = []
    for spelling in requested:
        name = str(spelling or "").strip().split("(", 1)[0]
        resolved = (name if counts[name] == 1 else None) if "." in name else simple.get(name)
        if resolved:
            found.append(resolved)
    return tuple(dict.fromkeys(found))
