"""Zero-LLM candidate pool expansion (Owner Class Roll-up + Main-File Cluster)
and protected static reranking.

Pure standard library: follows ``codesense/ql/`` isolation rules so both online
search and offline replay can share the exact same deterministic expansion and
slot-protection logic.
"""

from __future__ import annotations

import math
import posixpath
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

from codesense.ql.context import EvalContext
from codesense.ql.frag import Element, Evidence, Frag, UnitHit
from codesense.ql.operators.select import low_priority_kind_multipliers, rank_score

__all__ = [
    "DEFAULT_EXPANSION_CONFIG",
    "ExpandedPool",
    "ExpansionConfig",
    "expand_candidates",
    "protected_static_select",
]

_TYPE_KINDS = frozenset({"class", "interface", "enum", "record", "annotation_type", "type"})
_CALLABLE_KINDS = frozenset({"function", "method", "constructor"})
_DEFAULT_CLUSTER_KINDS = _CALLABLE_KINDS | _TYPE_KINDS


@dataclass(frozen=True, slots=True)
class ExpansionConfig:
    """Explicit knobs for Stage 1 expansion and Stage 2A protected selection."""

    pool_margin: int = 15
    min_owner_members: int = 2
    max_rollup_classes: int = 5
    god_class_pivot: int = 12
    god_class_scale: float = 24.0
    max_focus_files: int = 3
    min_focus_file_hits: int = 2
    focus_file_score_ratio: float = 0.70
    cluster_score_decay: float = 0.72
    max_cluster_additions: int = 6
    tail_orphan_score_ratio: float = 0.45

    def __post_init__(self) -> None:
        if (
            isinstance(self.pool_margin, bool)
            or not isinstance(self.pool_margin, int)
            or self.pool_margin < 0
        ):
            raise ValueError("pool_margin must be a non-negative integer")
        if self.min_owner_members < 1:
            raise ValueError("min_owner_members must be >= 1")
        if self.max_rollup_classes < 0 or self.max_cluster_additions < 0:
            raise ValueError("expansion caps must be non-negative")


DEFAULT_EXPANSION_CONFIG = ExpansionConfig()


@dataclass(frozen=True, slots=True)
class ExpandedPool:
    """Merged candidate pool retaining source attribution for protected ranking."""

    frag: Frag
    base_ordered: tuple[int, ...]
    base_scores: dict[int, float]
    rollup_added_ids: frozenset[int]
    cluster_added_ids: frozenset[int]
    focus_files: tuple[str, ...]
    addition_scores: dict[int, float]
    # Separate direct calls/references neighbors from same-owner contains siblings.
    cluster_neighbor_ids: frozenset[int] = frozenset()
    cluster_sibling_ids: frozenset[int] = frozenset()


def _norm_file(path: str) -> str:
    return posixpath.normpath(path.replace("\\", "/")) if path else ""


def _allows_types(target: Sequence[str]) -> bool:
    return not target or bool(_TYPE_KINDS.intersection(target))


def _allowed_cluster_kinds(target: Sequence[str]) -> frozenset[str]:
    if not target:
        return _DEFAULT_CLUSTER_KINDS
    expanded: set[str] = set()
    for kind in target:
        if kind == "callable":
            expanded.update(_CALLABLE_KINDS)
        elif kind == "type":
            expanded.update(_TYPE_KINDS)
        else:
            expanded.add(kind)
    return frozenset(expanded)


def expand_candidates(
    frag: Frag,
    ctx: EvalContext,
    *,
    limit: int,
    target: Sequence[str] = (),
    config: ExpansionConfig | None = None,
    excluded_ids: frozenset[int] = frozenset(),
) -> ExpandedPool:
    """Expand the top ``limit + pool_margin`` base pool via local graph structure.

    Runs in O(|V_pool| + |E_local|) with zero LLM calls:
    1. Normalized Owner Class Roll-up (damped by class member count M_C).
    2. Main-File Cluster expansion (1-hop calls/references + shared-owner siblings).

    ``excluded_ids`` holds symbol IDs explicitly rejected by the public semantic
    judge; they are excluded before expansion quotas and static selection.
    """
    cfg = config or DEFAULT_EXPANSION_CONFIG
    if not frag or limit <= 0:
        return ExpandedPool(
            frag=frag,
            base_ordered=(),
            base_scores={},
            rollup_added_ids=frozenset(),
            cluster_added_ids=frozenset(),
            focus_files=(),
            addition_scores={},
            cluster_neighbor_ids=frozenset(),
            cluster_sibling_ids=frozenset(),
        )

    target_tuple = tuple(target)
    kind_multipliers = low_priority_kind_multipliers(ctx, target_tuple)
    scored_all = sorted(
        (
            (
                rank_score(
                    frag,
                    sid,
                    dedup_cross_unit=ctx.dedup_cross_unit_terms,
                    kind_multipliers=kind_multipliers,
                ),
                -sid,
            )
            for sid in frag.nodes
            if sid not in excluded_ids
        ),
        reverse=True,
    )
    pool_limit = limit + cfg.pool_margin
    base_slice = scored_all[:pool_limit]
    base_ordered = tuple(-neg_sid for _, neg_sid in base_slice)
    base_scores = {-neg_sid: score for score, neg_sid in base_slice}
    base_set = set(base_ordered)
    top_limit_set = set(base_ordered[:limit])

    base_frag = frag.induced(base_set)
    addition_nodes: dict[int, Element] = {}
    addition_hits: dict[int, list[UnitHit]] = defaultdict(list)
    addition_scores: dict[int, float] = {}
    rollup_added: set[int] = set()
    cluster_added: set[int] = set()
    cluster_neighbor_added: set[int] = set()
    cluster_sibling_added: set[int] = set()

    # -- Submodule A: Normalized Owner Class Roll-up -------------------------
    if _allows_types(target_tuple) and cfg.max_rollup_classes > 0:
        owner_members: dict[int, list[tuple[float, str]]] = defaultdict(list)
        owner_elements: dict[int, Element] = {}
        allowed_types = _allowed_cluster_kinds(target_tuple) if target_tuple else _TYPE_KINDS
        for sid in base_ordered:
            member_score = base_scores[sid]
            member_sym = frag.nodes.get(sid) or ctx.symbols.get(sid)
            member_name = member_sym.name if member_sym is not None else str(sid)
            for edge in ctx.edges.in_edges(sid, kinds=("contains",)):
                owner_id = edge.source_id
                if owner_id in excluded_ids:
                    continue
                owner_sym = owner_elements.get(owner_id) or ctx.symbols.get(owner_id)
                if owner_sym is None or owner_sym.kind not in _TYPE_KINDS:
                    continue
                if target_tuple and owner_sym.kind not in allowed_types:
                    continue
                owner_elements[owner_id] = owner_sym
                owner_members[owner_id].append((member_score, member_name))

        scored_owners: list[tuple[float, int, int, tuple[str, ...]]] = []
        for owner_id, members in owner_members.items():
            count = len(members)
            if count < cfg.min_owner_members:
                continue
            members.sort(key=lambda item: item[0], reverse=True)
            top3 = members[:3]
            top3_mean = sum(score for score, _ in top3) / len(top3)
            coverage_gain = min(1.0, math.log(1.0 + count) / math.log(1.0 + 4.0))
            total_members = max(1, len(ctx.edges.out_edges(owner_id, kinds=("contains",))))
            size_damping = (
                1.0 / (1.0 + max(0, total_members - cfg.god_class_pivot) / cfg.god_class_scale)
            ) ** 0.5
            rollup_score = top3_mean * coverage_gain * size_damping
            scored_owners.append((rollup_score, count, owner_id, tuple(name for _, name in top3)))

        scored_owners.sort(key=lambda item: (item[0], item[1], -item[2]), reverse=True)
        added_new = 0
        for rollup_score, count, owner_id, sample_names in scored_owners:
            detail = f"rollup: {count} members ({', '.join(sample_names)})"
            hit = UnitHit(
                unit="rollup",
                signal="structural",
                detail=detail,
                field="structure",
                score=rollup_score,
            )
            if owner_id in top_limit_set:
                # Already in top-limit base; attach provenance without consuming a new slot.
                addition_nodes[owner_id] = owner_elements[owner_id]
                addition_hits[owner_id].append(hit)
                continue
            if added_new >= cfg.max_rollup_classes:
                continue
            addition_nodes[owner_id] = owner_elements[owner_id]
            addition_hits[owner_id].append(hit)
            addition_scores[owner_id] = max(addition_scores.get(owner_id, 0.0), rollup_score)
            rollup_added.add(owner_id)
            added_new += 1

    # -- Submodule B: Main-File Cluster Expansion ----------------------------
    focus_files: list[str] = []
    if cfg.max_focus_files > 0 and cfg.max_cluster_additions > 0 and base_ordered:
        max_score = max(base_scores[sid] for sid in base_ordered[:limit])
        by_file: dict[str, list[int]] = defaultdict(list)
        for sid in base_ordered[:limit]:
            sym = frag.nodes.get(sid) or ctx.symbols.get(sid)
            if sym is None or not sym.file:
                continue
            by_file[_norm_file(sym.file)].append(sid)

        ranked_files: list[tuple[float, int, str]] = []
        for file_path, sids in by_file.items():
            if len(sids) < cfg.min_focus_file_hits:
                continue
            file_top = max(base_scores[sid] for sid in sids)
            if max_score > 0 and file_top < cfg.focus_file_score_ratio * max_score:
                continue
            ranked_files.append((file_top, len(sids), file_path))
        ranked_files.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        focus_files = [file_path for _, _, file_path in ranked_files[: cfg.max_focus_files]]

        allowed_kinds = _allowed_cluster_kinds(target_tuple)
        already_claimed = base_set | rollup_added | excluded_ids
        cluster_candidates: dict[int, tuple[float, list[str], str, Element]] = {}
        neighbor_witnesses: set[int] = set()
        sibling_witnesses: set[int] = set()

        for file_path in focus_files:
            seeds = by_file[file_path]
            seed_owners: dict[int, tuple[float, str]] = {}
            for seed_id in seeds:
                seed_score = base_scores[seed_id]
                seed_sym = frag.nodes.get(seed_id) or ctx.symbols.get(seed_id)
                seed_name = seed_sym.name if seed_sym is not None else str(seed_id)
                neighbor_ids: set[int] = set()
                for edge in ctx.edges.out_edges(seed_id, kinds=("calls", "references")):
                    neighbor_ids.add(edge.target_id)
                for edge in ctx.edges.in_edges(seed_id, kinds=("calls", "references")):
                    neighbor_ids.add(edge.source_id)
                for edge in ctx.edges.in_edges(seed_id, kinds=("contains",)):
                    owner_id = edge.source_id
                    prev = seed_owners.get(owner_id)
                    if prev is None or seed_score > prev[0]:
                        seed_owners[owner_id] = (seed_score, seed_name)
                for cand_id in neighbor_ids:
                    if cand_id in already_claimed:
                        continue
                    cand_sym = ctx.symbols.get(cand_id)
                    if (
                        cand_sym is None
                        or cand_sym.kind not in allowed_kinds
                        or _norm_file(cand_sym.file) != file_path
                    ):
                        continue
                    cand_score = cfg.cluster_score_decay * seed_score
                    neighbor_witnesses.add(cand_id)
                    prev_entry = cluster_candidates.get(cand_id)
                    if prev_entry is None or cand_score > prev_entry[0]:
                        cluster_candidates[cand_id] = (cand_score, [seed_name], file_path, cand_sym)
                    elif seed_name not in prev_entry[1]:
                        prev_entry[1].append(seed_name)

            # Sibling members of already-hit owner classes in the same focus file.
            for owner_id, (owner_seed_score, seed_name) in seed_owners.items():
                for edge in ctx.edges.out_edges(owner_id, kinds=("contains",)):
                    cand_id = edge.target_id
                    if cand_id in already_claimed:
                        continue
                    cand_sym = ctx.symbols.get(cand_id)
                    if (
                        cand_sym is None
                        or cand_sym.kind not in allowed_kinds
                        or _norm_file(cand_sym.file) != file_path
                    ):
                        continue
                    cand_score = cfg.cluster_score_decay * owner_seed_score
                    sibling_witnesses.add(cand_id)
                    prev_entry = cluster_candidates.get(cand_id)
                    if prev_entry is None or cand_score > prev_entry[0]:
                        cluster_candidates[cand_id] = (cand_score, [seed_name], file_path, cand_sym)
                    elif seed_name not in prev_entry[1]:
                        prev_entry[1].append(seed_name)

        ranked_cluster = sorted(
            cluster_candidates.items(),
            key=lambda item: (item[1][0], len(item[1][1]), -item[0]),
            reverse=True,
        )
        for cand_id, (cand_score, seed_names, file_path, cand_sym) in ranked_cluster[
            : cfg.max_cluster_additions
        ]:
            hit = UnitHit(
                unit="cluster",
                signal="structural",
                detail=f"cluster: linked to {', '.join(seed_names[:2])} in {file_path}",
                field="structure",
                score=cand_score,
            )
            addition_nodes[cand_id] = cand_sym
            addition_hits[cand_id].append(hit)
            addition_scores[cand_id] = max(addition_scores.get(cand_id, 0.0), cand_score)
            cluster_added.add(cand_id)
            if cand_id in neighbor_witnesses:
                cluster_neighbor_added.add(cand_id)
            if cand_id in sibling_witnesses:
                cluster_sibling_added.add(cand_id)

    if addition_hits:
        additions_frag = Frag(
            nodes=addition_nodes,
            evidence={
                sid: Evidence(unit_hits=tuple(items)) for sid, items in addition_hits.items()
            },
        )
        merged_frag = base_frag | additions_frag
    else:
        merged_frag = base_frag

    return ExpandedPool(
        frag=merged_frag,
        base_ordered=base_ordered,
        base_scores=base_scores,
        rollup_added_ids=frozenset(rollup_added),
        cluster_added_ids=frozenset(cluster_added),
        focus_files=tuple(focus_files),
        addition_scores=addition_scores,
        cluster_neighbor_ids=frozenset(cluster_neighbor_added),
        cluster_sibling_ids=frozenset(cluster_sibling_added),
    )


def protected_static_select(
    expanded: ExpandedPool,
    ctx: EvalContext,
    *,
    limit: int,
    target: Sequence[str] = (),
    config: ExpansionConfig | None = None,
) -> list[int]:
    """Select final Top-K with MRR top-3 shield and per-source slot quotas."""
    cfg = config or DEFAULT_EXPANSION_CONFIG
    if limit <= 0 or not expanded.frag:
        return []

    base_ordered = expanded.base_ordered
    if not expanded.rollup_added_ids and not expanded.cluster_added_ids:
        return list(base_ordered[:limit])

    # 1. Top-3 MRR shield: base #1..#3 cannot be displaced by expansion additions.
    shield_count = min(3, limit, len(base_ordered))
    selected: list[int] = list(base_ordered[:shield_count])
    selected_set = set(selected)
    if len(selected) >= limit:
        return selected

    shield_floor = expanded.base_scores.get(selected[-1], 0.0) if selected else 0.0
    max_score = expanded.base_scores.get(base_ordered[0], 0.0) if base_ordered else 0.0

    # Per-source addition quota (for K=20 -> 3; for K=4..5 -> 1; for K<=3 -> 0).
    source_cap = min(3, limit // 6) if limit >= 6 else (1 if limit >= 4 else 0)

    # Count base hits per file for tail orphan convergence.
    file_counts: dict[str, int] = defaultdict(int)
    for sid in base_ordered[:limit]:
        sym = expanded.frag.nodes.get(sid) or ctx.symbols.get(sid)
        if sym is not None and sym.file:
            file_counts[_norm_file(sym.file)] += 1

    # Build candidate pool for slots #(shield+1)..#K.
    # Additions are capped strictly below shield_floor so they never top #3.
    remaining: list[tuple[float, int, str, int]] = []
    for sid in base_ordered[shield_count:]:
        if sid in selected_set:
            continue
        score = expanded.base_scores.get(sid, 0.0)
        if sid in expanded.rollup_added_ids:
            # Already in base pool beyond top-limit, boosted by rollup provenance.
            score = min(
                max(score, expanded.addition_scores.get(sid, 0.0)),
                max(0.0, shield_floor - 1e-4),
            )
            remaining.append((score, 0, "rollup", sid))
        else:
            remaining.append((score, 1, "base", sid))

    for sid in expanded.rollup_added_ids:
        if sid in selected_set or sid in expanded.base_scores:
            continue
        raw_score = expanded.addition_scores.get(sid, 0.0)
        capped = min(raw_score, max(0.0, shield_floor - 1e-4))
        remaining.append((capped, 0, "rollup", sid))

    for sid in expanded.cluster_added_ids:
        if sid in selected_set or sid in expanded.base_scores:
            continue
        raw_score = expanded.addition_scores.get(sid, 0.0)
        capped = min(raw_score, max(0.0, shield_floor - 1e-4))
        remaining.append((capped, 0, "cluster", sid))

    remaining.sort(key=lambda item: (item[0], item[1], -item[3]), reverse=True)

    used_rollup = 0
    used_cluster = 0
    tail_start = max(shield_count, limit - 4)
    cluster_queue = [
        (score, sid)
        for score, _, source, sid in remaining
        if source == "cluster" and sid not in selected_set
    ]
    cluster_idx = 0

    for score, _, source, sid in remaining:
        if len(selected) >= limit:
            break
        if sid in selected_set:
            continue
        if source == "rollup":
            if used_rollup >= source_cap:
                continue
            used_rollup += 1
            selected.append(sid)
            selected_set.add(sid)
            continue
        if source == "cluster":
            if used_cluster >= source_cap:
                continue
            used_cluster += 1
            selected.append(sid)
            selected_set.add(sid)
            continue

        # Base candidate in tail slots: prefer an unused focus-file companion
        # over a low-score single-hit peripheral file orphan.
        if (
            len(selected) >= tail_start
            and used_cluster < source_cap
            and max_score > 0
            and score < cfg.tail_orphan_score_ratio * max_score
        ):
            sym = expanded.frag.nodes.get(sid) or ctx.symbols.get(sid)
            file_key = _norm_file(sym.file) if sym is not None and sym.file else ""
            if file_key and file_counts.get(file_key, 0) <= 1:
                while (
                    cluster_idx < len(cluster_queue)
                    and cluster_queue[cluster_idx][1] in selected_set
                ):
                    cluster_idx += 1
                if cluster_idx < len(cluster_queue):
                    _, cluster_sid = cluster_queue[cluster_idx]
                    cluster_idx += 1
                    used_cluster += 1
                    selected.append(cluster_sid)
                    selected_set.add(cluster_sid)
                    continue

        selected.append(sid)
        selected_set.add(sid)

    if len(selected) < limit:
        for sid in base_ordered:
            if len(selected) >= limit:
                break
            if sid not in selected_set:
                selected.append(sid)
                selected_set.add(sid)

    return selected[:limit]
