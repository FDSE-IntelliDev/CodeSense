"""Post-selection 5-bucket gold loss partition and within-file function slot upper bound.

Strictly diagnostic: called ONLY after candidate pool selection finishes so
gold labels never influence retrieval or selection.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence

from evaluation.retrieval_metrics import (
    _hit_callable_name,
    _hit_class_name,
    _hit_file,
    _hit_kind,
)

__all__ = [
    "GRANULARITIES",
    "measure_opportunity",
]

GRANULARITIES = ("file", "function", "class")


def _item_symbol_id(item: object) -> int | None:
    sid = item.get("symbol_id") if isinstance(item, Mapping) else getattr(item, "symbol_id", None)
    return int(sid) if isinstance(sid, int) and not isinstance(sid, bool) else None


def _extract_identities(items: Sequence[object]) -> dict[str, set[str]]:
    """Extract normalized scoring identities matching ``_location_metrics``."""
    files: set[str] = set()
    functions: set[str] = set()
    classes: set[str] = set()
    for item in items:
        f = _hit_file(item)
        if f:
            files.add(f)
        fn = _hit_callable_name(item, file=f)
        if f and fn:
            functions.add(f"{f}:{fn}")
        if _hit_kind(item) == "class":
            cls_name = _hit_class_name(item, file=f)
            if f and cls_name:
                classes.add(f"{f}:{cls_name}")
    return {"file": files, "function": functions, "class": classes}


def measure_opportunity(
    *,
    gold: Mapping[str, set[str]],
    s0: Sequence[object],
    s5: Sequence[object],
    pool: Sequence[object],
    universe: Sequence[object],
) -> dict[str, object]:
    """Compute mutually exclusive 5-bucket gold partitions and within-file function upper bound.

    Preconditions asserted:
    - ``S5 ⊆ Pool ⊆ Universe`` (by symbol_id when available, and by scoring identities).
    - For every file ``f``, newly covered distinct gold functions ``h_f`` satisfy
      ``h_f <= c_f`` (number of suffix slots in ``pool`` belonging to file ``f``).

    The within-file function upper bound is strictly an oracle diagnostic
    (``Σ min(m_f, c_f - h_f)``) assuming S5, per-file slot counts, and existing
    function gold hits remain locked; it is NOT a predicted achievable gain.
    """
    s5_sids = {sid for item in s5 if (sid := _item_symbol_id(item)) is not None}
    pool_sids = {sid for item in pool if (sid := _item_symbol_id(item)) is not None}
    u_sids = {sid for item in universe if (sid := _item_symbol_id(item)) is not None}
    if s5_sids and pool_sids and u_sids:
        assert s5_sids <= pool_sids, "pool must contain all S5 symbol IDs"
        assert pool_sids <= u_sids, "universe U must contain all pool symbol IDs"

    id_s0 = _extract_identities(s0)
    id_s5 = _extract_identities(s5)
    id_pool = _extract_identities(pool)
    id_u = _extract_identities(universe)

    for dim in GRANULARITIES:
        assert id_s5[dim] <= id_pool[dim], f"S5 {dim} identities must be subset of pool"
        assert id_pool[dim] <= id_u[dim], f"pool {dim} identities must be subset of universe U"

    partitions: dict[str, dict[str, object]] = {}
    for dim in GRANULARITIES:
        g = set(gold.get(dim, set()))
        b_s5 = g & id_s5[dim]
        b_pool_added = (g & id_pool[dim]) - id_s5[dim]
        b_in_u_not_pool = (g & id_u[dim]) - id_pool[dim]
        b_in_s0_not_u = (g & id_s0[dim]) - id_u[dim]
        b_missed = g - (id_u[dim] | id_s0[dim])

        # Verify strict mutual exclusivity and conservation over gold set G.
        buckets = (b_s5, b_pool_added, b_in_u_not_pool, b_in_s0_not_u, b_missed)
        assert sum(len(b) for b in buckets) == len(g), f"non-conserving {dim} partition"
        partitions[dim] = {
            "gold_count": len(g),
            "counts": {
                "in_s5": len(b_s5),
                "pool_added": len(b_pool_added),
                "in_u_not_pool": len(b_in_u_not_pool),
                "in_s0_not_u": len(b_in_s0_not_u),
                "missed_everywhere": len(b_missed),
            },
            "identities": {
                "in_s5": sorted(b_s5),
                "pool_added": sorted(b_pool_added),
                "in_u_not_pool": sorted(b_in_u_not_pool),
                "in_s0_not_u": sorted(b_in_s0_not_u),
                "missed_everywhere": sorted(b_missed),
            },
        }

    # --- Within-file function slot upper bound ---
    # Identify pool suffix items (items in pool outside S5).
    if s5_sids:
        pool_suffix = [item for item in pool if _item_symbol_id(item) not in s5_sids]
    else:
        pool_suffix = list(pool[len(s5) :])

    suffix_slots_by_file: Counter[str] = Counter()
    for item in pool_suffix:
        f = _hit_file(item)
        if f:
            suffix_slots_by_file[f] += 1

    g_fn = set(gold.get("function", set()))
    pool_added_fn = (g_fn & id_pool["function"]) - id_s5["function"]
    missed_in_u_fn = (g_fn & id_u["function"]) - id_pool["function"]

    pool_added_by_file: dict[str, set[str]] = {}
    for ident in pool_added_fn:
        f = ident.split(":", 1)[0]
        pool_added_by_file.setdefault(f, set()).add(ident)

    missed_in_u_by_file: dict[str, set[str]] = {}
    for ident in missed_in_u_fn:
        f = ident.split(":", 1)[0]
        missed_in_u_by_file.setdefault(f, set()).add(ident)

    pool_files = id_pool["file"]
    same_file_missed = 0
    recoverable_total = 0
    per_file: dict[str, dict[str, object]] = {}
    all_relevant_files = sorted(
        set(suffix_slots_by_file) | set(pool_added_by_file) | set(missed_in_u_by_file)
    )
    for f in all_relevant_files:
        c_f = suffix_slots_by_file.get(f, 0)
        h_set = pool_added_by_file.get(f, set())
        m_set = missed_in_u_by_file.get(f, set())
        h_f = len(h_set)
        m_f = len(m_set)
        assert h_f <= c_f, f"file {f}: newly covered gold functions ({h_f}) > suffix slots ({c_f})"
        if f in pool_files:
            same_file_missed += m_f
        gain_f = min(m_f, c_f - h_f)
        recoverable_total += gain_f
        if m_f > 0 or h_f > 0:
            per_file[f] = {
                "file_in_pool": f in pool_files,
                "suffix_slots": c_f,
                "pool_added_gold_functions": h_f,
                "missed_in_u_gold_functions": m_f,
                "free_slots": c_f - h_f,
                "recoverable_upper_bound": gain_f,
                "pool_added_identities": sorted(h_set),
                "missed_in_u_identities": sorted(m_set),
            }

    recall_gain_upper_bound = (recoverable_total / len(g_fn)) if g_fn else None
    return {
        "partitions": partitions,
        "within_file_function_bound": {
            "gold_function_count": len(g_fn),
            "in_u_not_pool_count": len(missed_in_u_fn),
            "same_file_missed_count": same_file_missed,
            "recoverable_count": recoverable_total,
            "recall_gain_upper_bound": recall_gain_upper_bound,
            "per_file": per_file,
        },
    }
