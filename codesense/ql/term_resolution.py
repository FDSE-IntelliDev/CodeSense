"""Resolve canonical semantic terms onto exact project index surfaces."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from codesense.ql.context import EvalContext
from codesense.ql.fields import IndexField
from codesense.ql.store.base import Expansion, Posting

__all__ = [
    "ResolvedPosting",
    "TermResolver",
    "resolved_postings",
    "resolved_surfaces",
    "resolved_symbol_ids",
]


@dataclass(frozen=True, slots=True)
class ResolvedPosting:
    """One posting with the strongest eligible path to its indexed spelling."""

    posting: Posting
    surface: Expansion


def _path_priority(surface: Expansion) -> tuple[bool, float, str]:
    """Prefer an exact path, then higher score, then lexicographic reason."""
    return surface.reason != "exact", -surface.score, surface.reason


class TermResolver:
    """Query-local exact and expansion lookup with bounded lifetime caches."""

    def __init__(self, ctx: EvalContext) -> None:
        self._ctx = ctx
        self._surfaces: dict[str, tuple[Expansion, ...]] = {}
        self._resolved_postings: dict[str, tuple[ResolvedPosting, ...]] = {}
        self._postings: dict[str, tuple[Posting, ...]] = {}
        self._symbol_ids: dict[str, frozenset[int]] = {}
        self._symbol_languages: dict[int, str | None] = {}

    def surfaces(self, term: str) -> tuple[Expansion, ...]:
        """Return the indexed spellings with at least one eligible posting."""
        self.resolved_postings(term)
        return self._surfaces[term]

    def resolved_postings(self, term: str) -> tuple[ResolvedPosting, ...]:
        """Return eligible postings with one winning path per target, symbol and field."""
        cached = self._resolved_postings.get(term)
        if cached is not None:
            return cached

        # Indexed spellings usually case-fold, while some legacy annotations
        # preserve their original spelling. Consider both as exact before expansion.
        lookup_keys = dict.fromkeys((term.casefold(), term))
        candidates: dict[tuple[str, str | None], Expansion] = {
            (key, None): Expansion(key, 1.0, "exact") for key in lookup_keys
        }
        for key in lookup_keys:
            for surface in self._ctx.expansion.expand(key):
                scope = (surface.target, surface.target_language)
                previous = candidates.get(scope)
                if previous is None or _path_priority(surface) < _path_priority(previous):
                    candidates[scope] = surface

        eligible: list[Expansion] = []
        winners: dict[tuple[str, int, IndexField], ResolvedPosting] = {}
        target_postings: dict[str, Sequence[Posting]] = {}
        for surface in candidates.values():
            target = surface.target
            if target not in target_postings:
                target_postings[target] = self._ctx.postings.lookup(target)
            language = surface.target_language
            has_eligible_posting = False
            for posting in target_postings[target]:
                if language is not None and self._symbol_language(posting.symbol_id) != language:
                    continue
                has_eligible_posting = True
                match = (target, posting.symbol_id, posting.field)
                previous = winners.get(match)
                if previous is None or _path_priority(surface) < _path_priority(previous.surface):
                    winners[match] = ResolvedPosting(posting, surface)
            if has_eligible_posting:
                eligible.append(surface)

        resolved = tuple(winners.values())
        self._surfaces[term] = tuple(eligible)
        self._resolved_postings[term] = resolved
        return resolved

    def _symbol_language(self, symbol_id: int) -> str | None:
        """Resolve scoped matches using the indexed symbol's language."""
        if symbol_id not in self._symbol_languages:
            element = self._ctx.symbols.get(symbol_id)
            self._symbol_languages[symbol_id] = (
                (element.language or None) if element is not None else None
            )
        return self._symbol_languages[symbol_id]

    def postings(self, term: str) -> tuple[Posting, ...]:
        """Return stable postings deduplicated across resolved surfaces."""
        cached = self._postings.get(term)
        if cached is not None:
            return cached

        found: dict[tuple[int, IndexField], Posting] = {}
        for hit in self.resolved_postings(term):
            posting = hit.posting
            found.setdefault((posting.symbol_id, posting.field), posting)

        resolved = tuple(found.values())
        self._postings[term] = resolved
        return resolved

    def symbol_ids(self, term: str) -> frozenset[int]:
        cached = self._symbol_ids.get(term)
        if cached is not None:
            return cached

        resolved = frozenset(posting.symbol_id for posting in self.postings(term))
        self._symbol_ids[term] = resolved
        return resolved


def resolved_surfaces(
    term: str,
    ctx: EvalContext,
    *,
    resolver: TermResolver | None = None,
) -> tuple[Expansion, ...]:
    """Return exact-first indexed spellings with eligible postings."""
    return (resolver or TermResolver(ctx)).surfaces(term)


def resolved_postings(
    term: str,
    ctx: EvalContext,
    *,
    resolver: TermResolver | None = None,
) -> tuple[Posting, ...]:
    """Return stable postings deduplicated across resolved surfaces."""
    return (resolver or TermResolver(ctx)).postings(term)


def resolved_symbol_ids(
    term: str,
    ctx: EvalContext,
    *,
    resolver: TermResolver | None = None,
) -> frozenset[int]:
    """Return symbols matched by one canonical semantic term."""
    return (resolver or TermResolver(ctx)).symbol_ids(term)
