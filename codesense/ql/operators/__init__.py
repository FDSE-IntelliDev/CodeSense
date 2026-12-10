"""Query operators. Every one of them returns a ``Frag``."""

from codesense.ql.operators.hop import DEFAULT_MAX_DEGREE, DEFAULT_MAX_PATHS, hop, reach
from codesense.ql.operators.intent import DEFAULT_MAX_ITEMS, intent
from codesense.ql.operators.project import project
from codesense.ql.operators.select import (
    boost,
    cohere,
    degree,
    low_priority_kind_multipliers,
    only,
    rank_score,
    score_of,
    top,
)
from codesense.ql.operators.unit import eval_unit, match

__all__ = [
    "DEFAULT_MAX_DEGREE",
    "DEFAULT_MAX_ITEMS",
    "DEFAULT_MAX_PATHS",
    "degree",
    "boost",
    "cohere",
    "eval_unit",
    "hop",
    "intent",
    "low_priority_kind_multipliers",
    "match",
    "only",
    "project",
    "reach",
    "rank_score",
    "score_of",
    "top",
]
