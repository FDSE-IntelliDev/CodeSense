"""Resolve canonical semantic terms onto exact project index surfaces."""

from __future__ import annotations

import re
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


def _path_priority(surface: Expansion) -> tuple[int, float, str]:
    """Prefer exact/known affix equivalence before inferred expansion paths."""
    priority = 0 if surface.reason == "exact" else 1 if surface.reason == "normalized" else 2
    return priority, -surface.score, surface.reason


def _split_identifier_stdlib(term: str) -> tuple[str, ...]:
    """Split acronym/camel boundaries before folding, then punctuation separators."""
    separated = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", term)
    separated = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", separated)
    return tuple(
        dict.fromkeys(part.casefold() for part in re.split(r"[_\W]+", separated) if len(part) >= 2)
    )


class TermResolver:
    """Query-local exact and expansion lookup with bounded lifetime caches."""

    def __init__(self, ctx: EvalContext) -> None:
        self._ctx = ctx
        self._surfaces: dict[str, tuple[Expansion, ...]] = {}
        self._resolved_postings: dict[str, tuple[ResolvedPosting, ...]] = {}
        self._postings: dict[str, tuple[Posting, ...]] = {}
        self._symbol_ids: dict[str, frozenset[int]] = {}
        self._symbol_languages: dict[int, str | None] = {}
        self._target_postings: dict[str, Sequence[Posting]] = {}

    def _lookup(self, target: str) -> Sequence[Posting]:
        """Share exact index reads across related original terms within a query."""
        if target not in self._target_postings:
            self._target_postings[target] = self._ctx.postings.lookup(target)
        return self._target_postings[target]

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

        if self._ctx.normalize_identifier_affixes and term.isidentifier():
            stem = term.strip("_").casefold()
            if stem:
                # A bounded set covers private, trailing and dunder spellings;
                # no scan of the vocabulary or fuzzy recursion is needed.
                for target in (stem, "_" + stem, stem + "_", "__" + stem + "__"):
                    scope = (target, None)
                    normalized = Expansion(
                        target, self._ctx.normalized_identifier_weight, "normalized"
                    )
                    previous = candidates.get(scope)
                    if previous is None or _path_priority(normalized) < _path_priority(previous):
                        candidates[scope] = normalized

        eligible: list[Expansion] = []
        winners: dict[tuple[str, int, IndexField], ResolvedPosting] = {}
        for surface in candidates.values():
            target = surface.target
            language = surface.target_language
            has_eligible_posting = False
            for posting in self._lookup(target):
                if language is not None and self._symbol_language(posting.symbol_id) != language:
                    continue
                has_eligible_posting = True
                match = (target, posting.symbol_id, posting.field)
                previous = winners.get(match)
                if previous is None or _path_priority(surface) < _path_priority(previous.surface):
                    winners[match] = ResolvedPosting(posting, surface)
            if has_eligible_posting:
                eligible.append(surface)

        # Exact/affix variants of the same original term compete once per
        # field. Existing distinct expansion surfaces retain their old scoring.
        direct: dict[tuple[int, IndexField], ResolvedPosting] = {}
        for hit in winners.values():
            if hit.surface.reason in {"exact", "normalized"}:
                key = hit.posting.symbol_id, hit.posting.field
                if key not in direct or _path_priority(hit.surface) < _path_priority(
                    direct[key].surface
                ):
                    direct[key] = hit
        primary = tuple(
            hit
            for hit in winners.values()
            if hit.surface.reason not in {"exact", "normalized"}
            or direct[(hit.posting.symbol_id, hit.posting.field)] is hit
        )
        primary_matched = {(hit.posting.symbol_id, hit.posting.field) for hit in primary}
        subtokens = _split_identifier_stdlib(term) if self._ctx.subtoken_fallback else ()
        fallback: list[ResolvedPosting] = []
        if len(subtokens) >= 2:
            for token in subtokens:
                info = self._ctx.postings.term_info(token)
                # Planning consumes this resolver before satisfier scoring.
                # Do not publish generic child terms to either consumer.
                if info is None or info.icf_ratio < self._ctx.icf_floor:
                    continue
                surface = Expansion(token, self._ctx.subtoken_weight, "subtoken")
                has_fallback = False
                for posting in self._lookup(token):
                    if (posting.symbol_id, posting.field) not in primary_matched:
                        fallback.append(ResolvedPosting(posting, surface))
                        has_fallback = True
                if has_fallback:
                    eligible.append(surface)

        resolved = (*primary, *fallback)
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
