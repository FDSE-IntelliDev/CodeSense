"""Tests for Task 2: 5-bucket loss partition and within-file function slot upper bound."""

from __future__ import annotations

import pytest

from codesense.search import Hit
from evaluation.pool_opportunity import measure_opportunity


def _fn_hit(sid: int, name: str, file: str) -> Hit:
    return Hit(
        rank=sid,
        symbol_id=sid,
        name=name,
        kind="function",
        file=file,
        line=sid,
        score=1.0 / sid,
        qualified_name=name,
    )


def test_loss_partition() -> None:
    """G={a,b,c,d,e}, S5={a}, Pool={a,b}, U={a,b,c}, S0={a,b,c,d} -> 5 buckets each 1."""
    a, b, c, d = (
        _fn_hit(1, "a", "f.py"),
        _fn_hit(2, "b", "f.py"),
        _fn_hit(3, "c", "f.py"),
        _fn_hit(4, "d", "f.py"),
    )
    gold = {
        "file": {"f.py"},
        "function": {"f.py:a", "f.py:b", "f.py:c", "f.py:d", "f.py:e"},
        "class": set(),
    }
    res = measure_opportunity(
        gold=gold,
        s0=[a, b, c, d],
        s5=[a],
        pool=[a, b],
        universe=[a, b, c],
    )
    buckets = res["partitions"]["function"]["counts"]
    assert buckets == {
        "in_s5": 1,
        "pool_added": 1,
        "in_u_not_pool": 1,
        "in_s0_not_u": 1,
        "missed_everywhere": 1,
    }
    assert res["partitions"]["function"]["identities"] == {
        "in_s5": ["f.py:a"],
        "pool_added": ["f.py:b"],
        "in_u_not_pool": ["f.py:c"],
        "in_s0_not_u": ["f.py:d"],
        "missed_everywhere": ["f.py:e"],
    }


def test_no_suffix_slot_zero_gain() -> None:
    """When a file has hits only in S5 (zero suffix slots), recoverable gain is 0."""
    a = _fn_hit(1, "a", "f.py")
    b = _fn_hit(2, "b", "f.py")  # missed gold in U, same file f.py
    other = _fn_hit(3, "x", "other.py")  # suffix slot is in another file
    gold = {"file": {"f.py"}, "function": {"f.py:a", "f.py:b"}, "class": set()}
    res = measure_opportunity(
        gold=gold,
        s0=[a, b, other],
        s5=[a],
        pool=[a, other],
        universe=[a, b, other],
    )
    bound = res["within_file_function_bound"]
    assert bound["same_file_missed_count"] == 1
    assert bound["recoverable_count"] == 0
    assert bound["recall_gain_upper_bound"] == 0.0


def test_two_slots_one_required_gain_one() -> None:
    """File f.py has c=2 suffix slots, h=1 gold hit, m=2 more in U -> gain = min(2, 2-1) = 1."""
    s5_hit = _fn_hit(1, "g0", "f.py")
    suffix_gold = _fn_hit(2, "g1", "f.py")
    suffix_noise = _fn_hit(3, "noise", "f.py")
    missed_1 = _fn_hit(4, "g2", "f.py")
    missed_2 = _fn_hit(5, "g3", "f.py")
    gold = {
        "file": {"f.py"},
        "function": {"f.py:g0", "f.py:g1", "f.py:g2", "f.py:g3"},
        "class": set(),
    }
    res = measure_opportunity(
        gold=gold,
        s0=[s5_hit, suffix_gold, suffix_noise, missed_1, missed_2],
        s5=[s5_hit],
        pool=[s5_hit, suffix_gold, suffix_noise],
        universe=[s5_hit, suffix_gold, suffix_noise, missed_1, missed_2],
    )
    bound = res["within_file_function_bound"]
    assert bound["same_file_missed_count"] == 2
    assert bound["recoverable_count"] == 1
    assert bound["recall_gain_upper_bound"] == pytest.approx(0.25)


def test_no_function_gold_is_null() -> None:
    """Queries with empty function gold must return None for normalized recall gain."""
    a = _fn_hit(1, "a", "f.py")
    gold = {"file": {"f.py"}, "function": set(), "class": set()}
    res = measure_opportunity(gold=gold, s0=[a], s5=[a], pool=[a], universe=[a])
    assert res["within_file_function_bound"]["recoverable_count"] == 0
    assert res["within_file_function_bound"]["recall_gain_upper_bound"] is None
    assert res["partitions"]["function"]["counts"]["in_s5"] == 0
