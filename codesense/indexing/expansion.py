"""Assembling index artifacts into an expansion table QL understands.

The bridge between indexing and ql. The dependency is one-way: indexing
knows ql's data types, ql does not know indexing -- which is why this
function lives here rather than there.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING

from codesense.ql.store import Expansion, InMemoryExpansionTable

if TYPE_CHECKING:
    from codesense.lang.base import Language

__all__ = ["build_expansion_table"]


def build_expansion_table(
    *,
    lexical: Mapping[str, Sequence[tuple[str, float, str]]] | None = None,
    language: Language | None = None,
    languages: Iterable[Language] = (),
) -> InMemoryExpansionTable:
    """Build the expansion table.

    Lexical and vector rules apply to any language. A framework rule
    applies only to postings owned by the adapter that contributed it.
    The single-adapter argument remains compatible with existing callers.
    """
    table: dict[str, list[Expansion]] = {}
    adapters = languages if language is None else (language, *languages)
    for adapter in adapters:
        for key, entries in adapter.expansions().items():
            table.setdefault(key, []).extend(
                Expansion(target, score, reason, target_language=adapter.name)
                for target, score, reason in entries
            )
    for key, entries in (lexical or {}).items():
        table.setdefault(key, []).extend(
            Expansion(target, score, reason) for target, score, reason in entries
        )
    return InMemoryExpansionTable(table)
