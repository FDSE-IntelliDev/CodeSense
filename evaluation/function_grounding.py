"""Map trace read ranges to Java callables in a checked-out revision."""

from __future__ import annotations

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


class FunctionGrounder:
    """Resolve precise source ranges against Java declarations."""

    def __init__(self, repo_root: Path, scanner: JavaDeclarationScanner | None = None) -> None:
        self._repo_root = repo_root.resolve()
        self._scanner = scanner or JavaDeclarationScanner.for_java()
        self._cache: dict[Path, tuple[_CallableSpan, ...]] = {}

    def functions_in_range(self, file: str, start_line: int, end_line: int) -> tuple[str, ...]:
        """Return callables intersecting an inclusive source range."""
        matched = [
            span
            for span in self._spans(file)
            if span.line <= end_line and span.end_line >= start_line
        ]
        if start_line == end_line and matched:
            smallest = min(span.end_line - span.line for span in matched)
            matched = [span for span in matched if span.end_line - span.line == smallest]
        return tuple(dict.fromkeys(span.name for span in matched))

    def existing_functions(self, file: str, functions: Iterable[str]) -> tuple[str, ...]:
        """Return normalized requested functions declared by one Java file."""
        declared = {span.name for span in self._spans(file)}
        normalized = (normalize_function_name(function) for function in functions)
        return tuple(dict.fromkeys(name for name in normalized if name in declared))

    def _spans(self, file: str) -> tuple[_CallableSpan, ...]:
        path = (self._repo_root / file).resolve()
        if not path.is_relative_to(self._repo_root) or path.suffix != ".java":
            return ()
        if path in self._cache:
            return self._cache[path]
        try:
            source = path.read_text(encoding="utf-8")
            declarations = self._scanner.scan(source).declarations
            spans = tuple(
                sorted(
                    (
                        _CallableSpan(item.name, item.line, item.end_line)
                        for item in declarations
                        if item.kind in _CALLABLE_KINDS and item.name
                    ),
                    key=lambda span: (span.line, span.end_line, span.name),
                )
            )
        except Exception:  # noqa: BLE001 -- one bad trace file must degrade to file-level
            spans = ()
        self._cache[path] = spans
        return spans
