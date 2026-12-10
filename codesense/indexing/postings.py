"""Declarations into postings.

The one rule worth stating: **fields stay separate**. `buffer` in a symbol's
name and `buffer` in its javadoc are evidence of very different strength, and
collapsing them loses the only signal that distinguishes a class *about*
buffers from one that mentions them in passing.

Language-neutral apart from one hook: annotation arguments are shaped by the
language (`@PreAuthorize("@ss.hasPerm('sys:user')")` means nothing to a Go
tokeniser), so the adapter contributes those terms itself.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import PurePosixPath
import re
from typing import Any

from codesense.lang.base import Declaration
from codesense.text.split import words_of

__all__ = [
    "BODY_IDENTIFIER_SLOTS",
    "BODY_TERM_LIMIT",
    "DOC_TERM_LIMIT",
    "PostingTable",
    "body_terms",
    "declaration_terms",
    "path_terms",
]

#: Most words kept from a doc. Javadoc can run long, and taking all of it blows
#: up the df of common words.
DOC_TERM_LIMIT = 40

#: Bounded per-declaration budget for low-weight body postings.
BODY_TERM_LIMIT = 48
BODY_IDENTIFIER_SLOTS = 32

#: Placeholder file stems that carry no domain identity.
_PLACEHOLDER_STEMS = frozenset({"__init__", "__main__"})

#: Deterministic cleaning patterns for body string/bytes literals.
_URL_RE = re.compile(r"https?://", re.IGNORECASE)
_ESCAPE_RE = re.compile(r"\\(?:x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|[nrt0abfv\\'\" ])")
_FORMAT_OR_REGEX_CLASS_RE = re.compile(r"%[sdifrxXoOgGeEcba]|\{[^}]*\}|\[[^\]]+\]")
_LITERAL_SPLIT_RE = re.compile(r"[^A-Za-z0-9_]+")
_TECH_STRUCTURE_RE = re.compile(r"[._/:-]|(?<=[a-z0-9])(?=[A-Z])")
_HEX_HASH_RE = re.compile(r"^[0-9a-fA-F]{16,}$")
_ASCII_LETTER_RE = re.compile(r"[A-Za-z]")
_LITERAL_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "not",
        "with",
        "from",
        "that",
        "this",
        "are",
        "was",
        "were",
        "has",
        "have",
        "had",
        "but",
        "you",
        "your",
        "can",
        "will",
        "into",
        "out",
        "use",
        "using",
        "only",
        "when",
        "then",
        "else",
        "none",
        "true",
        "false",
        "null",
    }
)

Split = Callable[[str], Sequence[str]]


def path_terms(relative_path: str, split: Split) -> list[tuple[str, str]]:
    """Extract deduplicated low-weight path segment terms without file extensions."""
    normalized = relative_path.replace("\\", "/").strip("/")
    if not normalized:
        return []
    parts = list(PurePosixPath(normalized).parts)
    if not parts:
        return []
    # Strip the final extension only from the filename segment.
    last = PurePosixPath(parts[-1])
    stem = last.stem if last.suffix else last.name
    parts[-1] = "" if stem in _PLACEHOLDER_STEMS else stem

    seen: dict[str, None] = {}
    for segment in parts:
        if not segment:
            continue
        if segment.isalpha() and len(segment) >= 2:
            seen.setdefault(segment.casefold(), None)
        for token in split(segment):
            if len(token) >= 2:
                seen.setdefault(token, None)
    return [(term, "path") for term in seen]


def _extract_literal_tokens(raw_literal: str, split: Split) -> tuple[bool, list[str]]:
    """Apply four-stage deterministic filtering to a single body literal.

    Returns ``(is_structured, tokens)`` so structured technical strings (keys,
    headers, camelCase patterns, section names) take priority within the budget.
    """
    text = raw_literal.strip()
    if len(text) < 3 or len(text) > 160:
        return False, []
    if _URL_RE.search(text) or len(text.split()) > 10:
        return False, []
    cleaned = _FORMAT_OR_REGEX_CLASS_RE.sub(" ", _ESCAPE_RE.sub(" ", text))
    structured = bool(_TECH_STRUCTURE_RE.search(cleaned))
    min_len = 2 if structured else 3
    tokens: dict[str, None] = {}
    for piece in _LITERAL_SPLIT_RE.split(cleaned):
        if not piece or not _ASCII_LETTER_RE.search(piece) or _HEX_HASH_RE.fullmatch(piece):
            continue
        if piece.isalpha() and 3 <= len(piece) <= 40:
            lowered = piece.casefold()
            if lowered not in _LITERAL_STOPWORDS:
                tokens.setdefault(lowered, None)
        for token in split(piece):
            if min_len <= len(token) <= 40 and token not in _LITERAL_STOPWORDS:
                tokens.setdefault(token, None)
    return structured, list(tokens)


def body_terms(declaration: Declaration, split: Split) -> list[tuple[str, str]]:
    """Produce bounded low-weight body postings from identifiers and key literals."""
    if not declaration.body_identifiers and not declaration.body_literals:
        return []

    ident_terms: dict[str, None] = {}
    for identifier in declaration.body_identifiers:
        if not identifier:
            continue
        folded = identifier.casefold()
        if len(folded) >= 2 and folded.replace("_", "").isalpha():
            ident_terms.setdefault(folded, None)
        for token in split(identifier):
            if len(token) >= 2:
                ident_terms.setdefault(token, None)

    structured_literals: dict[str, None] = {}
    plain_literals: dict[str, None] = {}
    for literal in declaration.body_literals:
        is_structured, tokens = _extract_literal_tokens(literal, split)
        target = structured_literals if is_structured else plain_literals
        for token in tokens:
            target.setdefault(token, None)

    ident_list = list(ident_terms)
    selected: dict[str, None] = {}
    for term in ident_list[:BODY_IDENTIFIER_SLOTS]:
        selected.setdefault(term, None)
    for pool in (structured_literals, plain_literals):
        for term in pool:
            if len(selected) >= BODY_TERM_LIMIT:
                break
            selected.setdefault(term, None)
    if len(selected) < BODY_TERM_LIMIT:
        for term in ident_list[BODY_IDENTIFIER_SLOTS:]:
            if len(selected) >= BODY_TERM_LIMIT:
                break
            selected.setdefault(term, None)
    return [(term, "body") for term in selected]


def declaration_terms(
    declaration: Declaration,
    split: Split,
    language: Any = None,
    *,
    file_path: str = "",
) -> list[tuple[str, str]]:
    """Every (term, field) pair one declaration produces.

    ``split`` decides how identifiers break into words; passing a `Splitter`
    rather than `split_identifier` is what adds compound segmentation.
    """
    terms: list[tuple[str, str]] = []
    # Keep an exact, case-insensitive surface alongside the existing pieces.
    # The ordered mapping avoids doubling the term frequency for simple names
    # whose split form is already identical to their complete name.
    name_terms = dict.fromkeys((declaration.name.casefold(), *split(declaration.name)))
    terms += [(term, "name") for term in name_terms if term]
    terms += [(t, "container") for t in split(declaration.container)]
    terms += [(t, "signature") for t in split(declaration.signature)]
    terms += [(w, "doc") for w in words_of(declaration.doc, limit=DOC_TERM_LIMIT)]
    terms += [(m.lower(), "modifier") for m in declaration.modifiers]
    if file_path:
        terms += path_terms(file_path, split)
    terms += body_terms(declaration, split)
    if language is not None and hasattr(language, "annotation_terms"):
        terms += language.annotation_terms(declaration, split)
    return terms


class PostingTable:
    """Accumulates postings, then flattens them for serialisation.

    A class rather than a bare dict because the nesting (term to
    (symbol, field) to count) is easy to get subtly wrong at each call site,
    and because `refine` needs to reach inside it.
    """

    def __init__(self) -> None:
        self._by_term: dict[str, dict[tuple[int, str], int]] = defaultdict(lambda: defaultdict(int))

    def add(self, term: str, symbol_id: int, field: str, count: int = 1) -> None:
        self._by_term[term][(symbol_id, field)] += count

    def add_all(self, pairs: Iterable[tuple[str, str]], symbol_id: int) -> None:
        for term, field in pairs:
            self.add(term, symbol_id, field)

    def terms(self) -> Sequence[str]:
        return tuple(self._by_term)

    def symbols_for(self, term: str) -> Sequence[tuple[int, str]]:
        return tuple(self._by_term.get(term, ()))

    def refine(self, segment: Callable[[str], Sequence[str]]) -> int:
        """Add the pieces of any compound term, keeping the compound.

        Runs **after** the scan rather than during it, and that ordering is the
        point: segmenting `iostat` needs a lexicon built from the whole
        repository, which does not exist until the scan is done. Doing it here
        avoids a second parse -- the postings already say which symbols carry
        the compound, so its pieces inherit exactly those.

        Returns how many terms were segmented, so a build can report it.
        """
        segmented = 0
        for term in list(self._by_term):
            pieces = segment(term)
            if not pieces:
                continue
            segmented += 1
            for piece in pieces:
                for (symbol_id, field), count in self._by_term[term].items():
                    self.add(piece, symbol_id, field, count)
        return segmented

    def flatten(self) -> dict[str, list[dict[str, Any]]]:
        return {
            term: [
                {"symbol_id": sid, "field": field, "tf": tf}
                for (sid, field), tf in sorted(entries.items())
            ]
            for term, entries in sorted(self._by_term.items())
        }

    def count(self) -> int:
        return sum(len(entries) for entries in self._by_term.values())

    def vocabulary(self) -> Mapping[str, int]:
        """Term to the number of distinct symbols carrying it."""
        return {term: len({sid for sid, _ in entries}) for term, entries in self._by_term.items()}

    def __len__(self) -> int:
        return len(self._by_term)
