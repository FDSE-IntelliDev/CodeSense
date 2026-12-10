"""Read-only bounded source snippet slicing for optional LLM snippet reranking."""

from __future__ import annotations

from pathlib import Path

__all__ = ["SnippetReader", "read_symbol_snippet"]


class SnippetReader:
    """Cache decoded file lines within one query so 35 candidates open ~8 files."""

    def __init__(self, source_root: Path | None) -> None:
        self._root = source_root.expanduser().resolve() if source_root is not None else None
        self._lines_cache: dict[str, list[str] | None] = {}

    def read(
        self,
        file: str,
        line: int,
        end_line: int,
        *,
        signature: str = "",
        doc: str = "",
        max_lines: int = 18,
        max_chars: int = 600,
    ) -> str:
        """Return bounded source text, falling back to signature + doc when unavailable."""
        lines = self._load_lines(file)
        if lines is not None and line >= 1:
            start_idx = min(max(0, line - 1), len(lines))
            stop_line = end_line if end_line >= line else line + max_lines - 1
            end_idx = min(len(lines), start_idx + max_lines, max(start_idx + 1, stop_line))
            snippet = "\n".join(lines[start_idx:end_idx]).strip()
            if snippet:
                return _truncate(snippet, max_chars)
        parts = [part.strip() for part in (signature, doc) if part and part.strip()]
        return _truncate("\n".join(parts), max_chars)

    def _load_lines(self, file: str) -> list[str] | None:
        if self._root is None or not file:
            return None
        if file in self._lines_cache:
            return self._lines_cache[file]
        try:
            candidate = (self._root / file).resolve()
            if not candidate.is_relative_to(self._root) or not candidate.is_file():
                self._lines_cache[file] = None
                return None
            content = candidate.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            self._lines_cache[file] = None
            return None
        self._lines_cache[file] = content
        return content


def read_symbol_snippet(
    source_root: Path | None,
    file: str,
    line: int,
    end_line: int,
    *,
    signature: str = "",
    doc: str = "",
    max_lines: int = 18,
    max_chars: int = 600,
) -> str:
    """One-shot convenience wrapper around ``SnippetReader``."""
    return SnippetReader(source_root).read(
        file,
        line,
        end_line,
        signature=signature,
        doc=doc,
        max_lines=max_lines,
        max_chars=max_chars,
    )


def _truncate(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return text[: max_chars - 3].rstrip() + "..."
