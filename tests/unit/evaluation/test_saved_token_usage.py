"""Legacy provider usage is normalized in memory, preserving original reports."""

import copy
import json

from evaluation.viewer.reports import normalise_evaluation_report, read_evaluation_report


def test_existing_token_summary_only_backfills_missing_gold_counts_for_matching_cohort():
    from codesense.llm.usage import zero_token_usage
    from evaluation.retrieval_report import summarize_token_usage

    row = {
        "metrics": {"matched_files": ["A"], "matched_functions": [], "matched_classes": []},
        "runtime": {"token_usage": zero_token_usage().to_dict()},
    }
    saved = summarize_token_usage([row])
    saved.pop("matched_gold_counts", None)
    raw = {
        "summary": {"r": {"token_usage": saved}},
        "cases": [{"evaluation": {"routes": {"r": row}}}],
    }
    before = copy.deepcopy(raw)
    loaded = normalise_evaluation_report(raw)["summary"]["routes"]["r"]["token_usage"]
    assert loaded["matched_gold_counts"] == {"files": 1, "functions": 0, "classes": 0}
    assert {key: value for key, value in loaded.items() if key != "matched_gold_counts"} == saved
    assert raw == before
    raw["summary"]["r"]["token_usage"]["matched_gold_counts"] = {"files": 99}
    assert normalise_evaluation_report(raw)["summary"]["routes"]["r"]["token_usage"][
        "matched_gold_counts"
    ] == {"files": 99}
    raw["summary"]["r"]["token_usage"].pop("matched_gold_counts")
    raw["summary"]["r"]["token_usage"]["queries_with_usage"] = 9
    assert (
        "matched_gold_counts"
        not in normalise_evaluation_report(raw)["summary"]["routes"]["r"]["token_usage"]
    )


def test_old_claude_usage_is_backfilled_without_mutating_records_or_disk(tmp_path):
    raw = {
        "config": {"routes": ["claude-search"]},
        "summary": {"claude-search": {"completed": 1}},
        "cases": [
            {
                "evaluation": {
                    "routes": {
                        "claude-search": {
                            "metrics": {},
                            "runtime": {
                                "usage": {
                                    "input_tokens": 120,
                                    "cache_creation_input_tokens": 25750,
                                    "cache_read_input_tokens": 322722,
                                    "output_tokens": 4508,
                                },
                                "num_turns": 20,
                                "model_usage": {"model": {}},
                            },
                        }
                    }
                }
            }
        ],
    }
    path = tmp_path / "claude.json"
    path.write_text(json.dumps(raw))
    original = path.read_bytes()
    before = copy.deepcopy(raw)
    snapshot = read_evaluation_report(path)
    result = snapshot["records"][0]["evaluation"]["routes"]["claude-search"]
    assert result["runtime"]["token_usage"]["total_tokens"] == 353100
    assert (
        result["runtime"]["usage"]
        == raw["cases"][0]["evaluation"]["routes"]["claude-search"]["runtime"]["usage"]
    )
    usage = snapshot["summary"]["routes"]["claude-search"]["token_usage"]
    assert (
        usage["queries_with_usage"] == 1
        and usage["completed"]["unique_input_tokens"]["mean"] == 25870
    )
    assert path.read_bytes() == original
    normalise_evaluation_report(raw)
    assert raw == before


def test_saved_normalized_usage_and_summaries_win_and_missing_codesense_stays_missing():
    raw = {
        "summary": {"r": {"token_usage": {"keep": True}}},
        "cases": [
            {
                "evaluation": {
                    "routes": {
                        "r": {
                            "metrics": {},
                            "runtime": {
                                "token_usage": {
                                    "schema_version": "token-usage:1",
                                    "protocol": "none",
                                    "llm_calls": 0,
                                    "usage_available": True,
                                    "uncached_input_tokens": 0,
                                    "cache_creation_input_tokens": 0,
                                    "cache_read_input_tokens": 0,
                                    "output_tokens": 0,
                                },
                                "usage": {"input_tokens": 999, "output_tokens": 999},
                            },
                        },
                        "unknown": {"metrics": {}},
                    }
                }
            }
        ],
    }
    before = copy.deepcopy(raw)
    snapshot = normalise_evaluation_report(raw)
    assert snapshot["summary"]["routes"]["r"]["token_usage"] == {"keep": True}
    assert "runtime" not in snapshot["records"][0]["evaluation"]["routes"]["unknown"]
    assert "token_usage" not in snapshot["summary"]["routes"].get("unknown", {})
    assert raw == before
