import json
from dataclasses import replace

import pytest

from codesense.ql.frag import Element, Frag
from codesense.search import _namespace
from tests.unit.evaluation.test_script_replay import replay_input  # noqa: F401
from tests.unit.ql.test_expansion_and_rerank import _build_expansion_fixture


def observer(ctx):
    from evaluation.oracle_funnel import ScriptObserver

    return ScriptObserver(ctx, {"statusbar/bar.py"}, {"statusbar/bar.py:TextBase.paintEvent"})


def test_multi_top_and_auxiliary():
    ctx, frag = _build_expansion_fixture()
    obs = observer(ctx)
    original = _namespace(ctx)
    ns = obs.wrap_namespace(original)
    primary = frag.induced([201])
    assert obs.pre_top(primary)["candidate_count"] == 1 and not obs.has_top_call
    out = ns["boost"](primary, frag)
    assert out.nodes == primary.nodes
    assert obs.calls[-1].boost_inputs["aux"]["matched_gold_functions"]
    assert not obs.calls[-1].matched_gold_functions
    assert obs.observed()["matched_gold_functions"]
    first = ns["top"](frag, 1)
    assert obs.pre_top(first)["candidate_count"] == len(frag)
    last = ns["top"](out, n=1)
    assert obs.pre_top(last)["candidate_count"] == 1
    assert obs.pre_top(first)["candidate_count"] == len(frag)
    assert ns["cohere"](frag) == original["cohere"](frag)
    assert (
        obs.calls[-1].cohere_rank_changes["statusbar/bar.py:TextBase.paintEvent"]["before_rank"]
        == 1
    )


def test_unique_candidates_share_scoring_identity():
    ctx, _ = _build_expansion_fixture()
    e = Element(1, "face_lon", "method", "grid.py", (1041, 1045), qualified_name="Grid.face_lon")
    from evaluation.oracle_funnel import ScriptObserver

    obs = ScriptObserver(ctx, {"grid.py"}, {"grid.py:Grid.face_lon"})
    s = obs.summarize(Frag(nodes={1: e, 2: replace(e, symbol_id=2, span=(1052, 1056))}))
    assert s["candidate_count"] == 2 and len(s["matched_gold_functions"]) == 1


def test_conservation_and_budget():
    from evaluation.oracle_funnel import classify_gold_losses

    def loss(g, seen, s0, s5, s6, k=20):
        return classify_gold_losses(
            gold=set(g), m_s_minus_1=set(seen), m_s0=set(s0), m_s5=set(s5), m_s6=set(s6), limit=k
        )

    r = loss("ab", "", "", "a", "a")
    assert r["retrieval_miss"] == ["b"] and r["recovered_after_s0"] == r["recovered_from_zero"] == [
        "a"
    ]
    assert sum(r["counts"].values()) == 2
    assert loss("abc", "abc", "a", "a", "a")["composition_loss"] == ["b", "c"]
    r = loss("abcd", "abcd", "abc", "a", "abc", 2)
    assert r["budget_loss_count"] == r["achievable_ranking_loss_count"] == 1
    assert r["irreducible_budget_overflow"] == 2
    assert loss("a", "a", "a", "a", "a")["shares"] is None
    with pytest.raises(AssertionError):
        loss("a", "a", "a", "a", "")


def test_priority():
    from evaluation.oracle_funnel import decide_priority

    for key in ("ranking_loss", "pre_pool_loss", "retrieval_miss", "composition_loss"):
        assert decide_priority({key: 1.0})["drivers"] == [key]
    assert decide_priority({"ranking_loss": 0.6, "pre_pool_loss": 0.4})["drivers"] == [
        "ranking_loss",
        "pre_pool_loss",
    ]
    assert not decide_priority(None)["drivers"]


def test_parity():
    from evaluation.oracle_funnel import verify_s5_parity

    hit = dict(
        file="a.py", qualified_name="A.x", kind="function", line=3, score=0.6, source="codegen"
    )
    r = dict(
        actual_route="codegen",
        hits=[hit, dict(hit, line=4)],
        metrics=dict(file_recall=1),
        supplementation=dict(accepted_count=0),
    )
    assert verify_s5_parity(r, r)["matched"]
    for change in (
        dict(hits=r["hits"][::-1]),
        dict(hits=[dict(hit, score=1), r["hits"][1]]),
        dict(supplementation=dict(accepted_count=1)),
        dict(metrics=dict(file_recall=0.99)),
    ):
        assert not verify_s5_parity(r, {**r, **change})["matched"]


@pytest.fixture
def offline(replay_input, tmp_path):  # noqa: F811
    from evaluation.script_replay import replay_evaluation

    path, indexes, data = replay_input
    original = replay_evaluation(path, indexes_dir=indexes)
    path.write_text(json.dumps(original))
    root = tmp_path / next(indexes.iterdir()).name / "a"
    root.mkdir(parents=True)
    (root / "Pooled.java").write_text("class Pooled {}\n" * 200)
    return dict(
        report_path=path,
        indexes_dir=indexes,
        projects_dir=tmp_path,
        frozen_pool_output_path=tmp_path / "pool.json",
        output_path=tmp_path / "analysis.json",
    )


def test_frozen_gate(offline):
    from evaluation.oracle_funnel import analyze_oracle_funnel

    result = analyze_oracle_funnel(**offline)
    assert result["parity_passed"]
    candidate = json.loads(offline["frozen_pool_output_path"].read_text())["pools"][0][
        "candidates"
    ][0]
    assert (
        candidate["snippet"]
        and {
            "candidate_id",
            "symbol_id",
            "source",
            "static_rank",
            "end_line",
            "qualified_name",
            "evidence",
        }
        <= candidate.keys()
    )
    data = json.loads(offline["report_path"].read_text())
    data["cases"][0]["evaluation"]["routes"]["codegen"]["hits"][0]["score"] += 1
    offline["report_path"].write_text(json.dumps(data))
    result = analyze_oracle_funnel(
        **dict(offline, frozen_pool_output_path=offline["output_path"].with_name("bad.json"))
    )
    assert not result["parity_passed"] and not result["decisions"]
    assert not offline["output_path"].with_name("bad.json").exists()


def test_manual_entry(offline, monkeypatch, capsys):
    from scripts import analyze_oracle_funnel as script

    for key, value in offline.items():
        monkeypatch.setattr(script, key.upper().removesuffix("_PATH"), str(value))
    monkeypatch.setattr(script, "BENCHMARK", "")
    monkeypatch.setattr(script, "COHORT_REPORTS", ())
    script.main()
    assert "2/2" in capsys.readouterr().out


def test_pre_rerank_reconstructs_only_missing_sources():
    from evaluation.oracle_funnel import verify_s5_parity

    base = dict(file="a.py", qualified_name="A.x", kind="method", line=4, score=1)
    other = dict(base, line=6)
    offline = dict(
        actual_route="codegen",
        supplementation={"accepted_count": 1},
        hits=[dict(base, source="codegen"), dict(other, source="lexical_backfill")],
    )
    online = dict(offline, hits=[other], pre_rerank={"hits": [base, other]})
    assert verify_s5_parity(online, offline)["matched"]
    online["pre_rerank"]["hits"][1] = dict(other, source="codegen")
    assert not verify_s5_parity(online, offline)["matched"]


def test_skipped_rows_require_no_artifact_or_index(offline):
    from evaluation.oracle_funnel import analyze_oracle_funnel

    path = offline["report_path"]
    data = json.loads(path.read_bytes())
    data["cases"].append(
        dict(query_id="skipped", repo="owner/missing", evaluation=dict(skipped=True, routes={}))
    )
    path.write_text(json.dumps(data))
    result = analyze_oracle_funnel(**offline)
    assert result["skipped_query_ids"] == ["skipped"]
    assert result["parity_passed"] and result["parity_total"] == 2
