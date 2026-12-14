"""Offline coverage of LocBench source preparation, without model calls."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
from dataclasses import FrozenInstanceError
from pathlib import Path
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

import pytest

from evaluation.trace_adapters import locbench


def make_row(instance_id="case-1", **overrides):
    """Build a valid raw record and preserve arbitrary upstream fields."""
    row = {
        "instance_id": instance_id,
        "repo": "org/project",
        "base_commit": "abc123",
        "patch": "+++ b/pkg/cache.py\n+++ b/pkg/io.py\n",
        "problem_statement": "Improve reusable data access across concurrent workers. " * 4,
        "category": "Performance Issue",
        "edit_functions": ["pkg/cache.py:Cache.retrieve", "pkg/io.py:read_data"],
        "added_functions": ["pkg/cache.py:Cache.prefetch"],
        "test_patch": "original test patch",
        "extra": {"preserve": True},
    }
    return row | overrides


@pytest.mark.parametrize(
    "kwargs",
    [
        {"min_prod_files": -1},
        {"min_prod_files": True},
        {"min_prod_dirs": 1.5},
        {"max_per_repo": "2"},
        {"exclude_traceback": 1},
        {"exclude_pr_summary": "false"},
        {"categories": ()},
        {"categories": (" ",)},
        {"categories": "Performance Issue"},
        {"categories": (None,)},
        {"min_problem_chars": 20, "max_problem_chars": 10},
    ],
)
def test_filter_config_validates_types_and_bounds(kwargs):
    with pytest.raises(ValueError):
        locbench.LocBenchFilterConfig(**kwargs)


def test_filter_config_is_immutable_and_normalizes_categories():
    config = locbench.LocBenchFilterConfig(categories=(" Performance Issue ",))
    assert config.categories == ("Performance Issue",)
    with pytest.raises(FrozenInstanceError):
        config.min_prod_files = 1


def test_download_locbench_raw_paginates_writes_atomically_and_reuses_cache(tmp_path):
    calls = []

    def opener(url, *, timeout):
        query = parse_qs(urlsplit(url).query)
        calls.append((query, timeout))
        offset = int(query["offset"][0])
        records = [make_row(str(i)) for i in range(offset, min(offset + 2, 3))]
        return io.BytesIO(
            json.dumps({"rows": [{"row": row} for row in records], "num_rows_total": 3}).encode()
        )

    path = tmp_path / "raw.json"
    locbench.download_locbench_raw(path, page_size=2, timeout=7, opener=opener)
    raw = json.loads(path.read_text())
    assert raw["schema_version"] == "locbench-raw:1"
    assert raw["source"]["num_rows"] == len(raw["rows"]) == 3
    assert [call[0]["offset"] for call in calls] == [["0"], ["2"]]
    assert all(call[1] == 7 for call in calls)
    assert locbench.download_locbench_raw(path, opener=opener) == path
    assert len(calls) == 2
    locbench.download_locbench_raw(path, page_size=2, overwrite=True, opener=opener)
    assert len(calls) == 4
    assert list(tmp_path.iterdir()) == [path]


def test_download_retries_and_preserves_existing_cache_on_failure(tmp_path):
    path = tmp_path / "raw.json"
    path.write_text("original cache")
    calls = []

    def failing(url, *, timeout):
        calls.append(url)
        raise URLError("offline")

    with pytest.raises(URLError):
        locbench.download_locbench_raw(path, overwrite=True, max_retries=2, opener=failing)
    assert len(calls) == 3
    assert path.read_text() == "original cache"
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("envelope", [None, "rows", "cases", "raw", "jsonl"])
def test_load_locbench_raw_accepts_wrapped_json_list_and_jsonl_and_computes_sha256(
    tmp_path, envelope
):
    records = [make_row("one"), make_row("two")]
    data = records
    if envelope in {"rows", "cases"}:
        data = {envelope: records}
    elif envelope == "raw":
        data = {
            "schema_version": "locbench-raw:1",
            "source": {"dataset": "test/source"},
            "rows": records,
        }
    content = "\n".join(map(json.dumps, records)) if envelope == "jsonl" else json.dumps(data)
    path = tmp_path / "input.json"
    path.write_text(content, encoding="utf-8")
    rows, source = locbench.load_locbench_raw(path)
    assert rows == records
    assert source["raw_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    if envelope == "raw":
        assert source["dataset"] == "test/source"


@pytest.mark.parametrize(
    "field,value",
    [("repo", None), ("edit_functions", "bad"), ("edit_functions", [None]), ("patch", 7)],
)
def test_load_locbench_raw_rejects_invalid_required_fields(tmp_path, field, value):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps([make_row(**{field: value})]))
    with pytest.raises(ValueError, match=r"record 0.*" + field):
        locbench.load_locbench_raw(path)


def test_load_locbench_raw_rejects_missing_required_fields(tmp_path):
    path = tmp_path / "bad.jsonl"
    bad = make_row()
    del bad["base_commit"]
    path.write_text(json.dumps(make_row()) + "\n" + json.dumps(bad))
    with pytest.raises(ValueError, match=r"line 2.*base_commit"):
        locbench.load_locbench_raw(path)


def test_extract_patch_files_and_prod_python_path_rules():
    patch = "\n".join(
        [
            "+++ b/./pkg\\cache.py",
            "+++ b/pkg/cache.py",
            "+++ /dev/null",
            "+++ b/tests/test_cache.py",
            "+++ b/pkg/io.py",
            "--- a/deleted.py",
        ]
    )
    assert locbench.extract_patch_files(patch) == [
        "pkg/cache.py",
        "tests/test_cache.py",
        "pkg/io.py",
    ]
    for path in ("pkg/cache.py", "cache.py", "./pkg\\cache.py"):
        assert locbench.is_prod_python_path(path)
    for path in (
        "tests/a.py",
        "test/a.py",
        "pkg/test_cache.py",
        "pkg/cache_test.py",
        "pkg/conftest.py",
        "pkg/test.py",
        "docs/a.py",
        "doc/a.py",
        "example/a.py",
        "examples/a.py",
        "benchmarks/a.py",
        "benchmark/a.py",
        "asv_bench/a.py",
        ".github/a.py",
        "testing/a.py",
        "pkg/setup.py",
        "vendor/a.py",
        "_vendor/a.py",
        ".venv/a.py",
        "build/a.py",
        "dist/a.py",
        "__pycache__/a.py",
        "a.ts",
        "../a.py",
        "/a.py",
        "C:/a.py",
    ):
        assert not locbench.is_prod_python_path(path), path


def test_extract_prod_functions_normalizes_and_deduplicates():
    functions = [
        "./pkg\\cache.py:Cache.retrieve",
        "pkg/cache.py:Cache.retrieve",
        "tests/cache.py:helper",
        "pkg/cache.py:",
        "malformed",
        None,
        "pkg/io.py:read_data",
    ]
    assert locbench.extract_prod_functions(functions, {"pkg/cache.py", "pkg/io.py"}) == [
        "pkg/cache.py:Cache.retrieve",
        "pkg/io.py:read_data",
    ]


@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"category": "Bug"}, "category"),
        ({"patch": "+++ b/pkg/cache.py"}, "min_prod_files"),
        ({"edit_functions": ["pkg/cache.py:Cache.retrieve"]}, "min_edit_functions"),
        (
            {"problem_statement": "Traceback (most recent call last)\n" + "details " * 30},
            "exclude_traceback",
        ),
        ({"problem_statement": 'File "app.py", line 23\n' + "details " * 30}, "exclude_traceback"),
        ({"problem_statement": "[MRG] improve access\n" + "details " * 30}, "exclude_pr_summary"),
        ({"problem_statement": "WIP: improve access\n" + "details " * 30}, "exclude_pr_summary"),
        ({"problem_statement": "PR: improve access\n" + "details " * 30}, "exclude_pr_summary"),
        (
            {"problem_statement": "New feature\n#### Reference Issue\n" + "details " * 30},
            "exclude_pr_summary",
        ),
        (
            {"problem_statement": "New feature\nCloses #123\n" + "details " * 30},
            "exclude_pr_summary",
        ),
        ({"problem_statement": "short"}, "problem_length"),
        ({"problem_statement": "x" * 2501}, "problem_length"),
        (
            {"problem_statement": "details " * 30 + "\n```python\ndef retrieve():\n    pass\n```"},
            "exclude_pasted_target_def",
        ),
    ],
)
def test_filter_records_each_hard_rule_reports_first_rejection(overrides, reason):
    row = make_row(**overrides)
    result = locbench.filter_locbench_records([row], locbench.LocBenchFilterConfig())
    assert not result["cases"]
    assert result["rejected"][0]["rejected_by"] == reason
    assert result["summary"]["rejection_reasons"] == {reason: 1}


@pytest.mark.parametrize(
    "body",
    [
        "Provide better reusable caching. ",
        "Prevent redundant work. ",
        "Problem with access. ",
        "def retrieve(): described as plain prose. ",
        "Only a name: retrieve and read_data. ",
        "\n```python\ndef unrelated():\n    pass\n```\n",
    ],
)
def test_filter_pasted_def_only_checks_target_names_in_code_fences(body):
    result = locbench.filter_locbench_records(
        [make_row(problem_statement=body + "details " * 30)], locbench.LocBenchFilterConfig()
    )
    assert len(result["cases"]) == 1


def test_filter_records_funnel_summary_conserves_counts_and_is_deterministic():
    records = [
        make_row("ok"),
        make_row("category", category="Bug"),
        make_row("files", patch=""),
        make_row("functions", edit_functions=[]),
        make_row("length", problem_statement="short"),
    ]
    result = locbench.filter_locbench_records(records, locbench.LocBenchFilterConfig())
    summary = result["summary"]
    assert summary["total_raw_rows"] == summary["kept_count"] + summary["rejected_count"] == 5
    assert sum(summary["rejection_reasons"].values()) == summary["rejected_count"] == 4
    assert [stage["remaining"] for stage in summary["funnel"]] == [5, 4, 3, 2, 2, 2, 1, 1]
    assert summary["category_counts"] == {"Performance Issue": 1}
    assert summary["repo_counts"] == {"org/project": 1}
    assert summary["unique_repos"] == 1
    assert result == locbench.filter_locbench_records(records, locbench.LocBenchFilterConfig())


def test_filter_optional_rules_and_disabled_gates():
    config = locbench.LocBenchFilterConfig(min_prod_dirs=2)
    result = locbench.filter_locbench_records([make_row()], config)
    assert result["rejected"][0]["rejected_by"] == "min_prod_dirs"
    config = locbench.LocBenchFilterConfig(
        exclude_traceback=False,
        exclude_pr_summary=False,
        exclude_pasted_target_def=False,
        allowed_repos=("org/project",),
        max_per_repo=1,
    )
    body = (
        "[PR] Traceback (most recent call last)\n```\ndef retrieve(): pass\n```\n" + "detail " * 30
    )
    records = [
        make_row("z", problem_statement=body),
        make_row("a", problem_statement=body),
        make_row("other", repo="other/repo"),
    ]
    result = locbench.filter_locbench_records(records, config)
    assert [case["instance_id"] for case in result["cases"]] == ["a"]
    assert {row["instance_id"]: row["rejected_by"] for row in result["rejected"]} == {
        "other": "allowed_repos",
        "z": "max_per_repo",
    }
    assert result == locbench.filter_locbench_records(list(reversed(records)), config)
    assert [stage["stage"] for stage in result["summary"]["funnel"]][-2:] == [
        "allowed_repos",
        "max_per_repo",
    ]


def test_diagnostics_compute_file_stem_overlap_leaked_symbols_and_dir_count():
    row = make_row(problem_statement="The cache is slow and retrieve repeats work. " * 5)
    row["patch"] += "+++ b/tests/test_io.py\n"
    original = json.loads(json.dumps(row))
    result = locbench.filter_locbench_records([row], locbench.LocBenchFilterConfig())
    case = result["cases"][0]
    assert case["raw"] == row == original
    derived = case["derived"]
    assert derived["prod_py_files"] == ["pkg/cache.py", "pkg/io.py"]
    assert derived["non_prod_patch_files"] == ["tests/test_io.py"]
    assert derived["prod_dir_count"] == 1
    assert derived["prod_added_functions"] == ["pkg/cache.py:Cache.prefetch"]
    assert derived["diagnostics"] == {
        "problem_char_count": len(row["problem_statement"].strip()),
        "has_code_fence": False,
        "has_file_stem_overlap": True,
        "leaked_symbol_names": ["retrieve"],
    }


def test_empty_records_and_inclusive_length_bounds():
    config = locbench.LocBenchFilterConfig(min_problem_chars=150, max_problem_chars=150)
    result = locbench.filter_locbench_records(
        [make_row(problem_statement=" " + "x" * 150 + " ")], config
    )
    assert len(result["cases"]) == 1
    empty = locbench.filter_locbench_records([], config)
    assert empty["summary"]["kept_count"] == empty["summary"]["rejected_count"] == 0
    assert all(stage["remaining"] == 0 for stage in empty["summary"]["funnel"])


def test_prepare_locbench_dataset_writes_filtered_and_rejected_json_with_sha256(tmp_path):
    raw_path, output, rejected = [
        tmp_path / name for name in ("raw.json", "out.json", "rejected.json")
    ]
    records = [make_row(), make_row("bad", category="Bug")]
    raw_path.write_text(
        json.dumps(
            {"source": {"dataset": "fixture/source", "split": "validation"}, "rows": records}
        )
    )
    original = raw_path.read_bytes()

    def offline(*args, **kwargs):
        pytest.fail("cache reuse must not invoke network")

    summary = locbench.prepare_locbench_dataset(
        raw_path=raw_path,
        output_path=output,
        rejected_output_path=rejected,
        filter_config=locbench.LocBenchFilterConfig(),
        opener=offline,
    )
    result = json.loads(output.read_text())
    audit = json.loads(rejected.read_text())
    assert result["schema_version"] == "locbench-filtered:1"
    assert audit["schema_version"] == "locbench-rejected:1"
    assert result["summary"] == summary
    assert summary["kept_count"] == audit["rejected_count"] == 1
    assert result["source"]["raw_sha256"] == hashlib.sha256(original).hexdigest()
    assert result["source"]["dataset"] == "fixture/source"
    assert result["source"]["split"] == "validation"
    assert result["source"]["total_raw_rows"] == 2
    assert result["cases"][0]["raw"] == records[0]
    assert audit["rejected"][0]["rejected_by"] == "category"
    assert raw_path.read_bytes() == original
    assert {file.name for file in tmp_path.iterdir()} == {"raw.json", "out.json", "rejected.json"}


@pytest.mark.parametrize("collision", ["raw-output", "raw-rejected", "output-rejected"])
def test_prepare_rejects_path_collisions_before_network_or_mutation(tmp_path, collision):
    raw_path, output, rejected = [
        tmp_path / name for name in ("raw.json", "out.json", "rejected.json")
    ]
    raw_path.write_text("precious raw")
    if collision == "raw-output":
        output = raw_path
    elif collision == "raw-rejected":
        rejected = raw_path
    else:
        rejected = output
    with pytest.raises(ValueError, match="distinct"):
        locbench.prepare_locbench_dataset(
            raw_path=raw_path,
            output_path=output,
            rejected_output_path=rejected,
            filter_config=locbench.LocBenchFilterConfig(),
            overwrite_raw=True,
            opener=lambda *args, **kwargs: pytest.fail("must validate before download"),
        )
    assert raw_path.read_text() == "precious raw"


def test_loader_accepts_single_record_jsonl(tmp_path):
    path = tmp_path / "single.jsonl"
    path.write_text(json.dumps(make_row()) + "\n")
    assert locbench.load_locbench_raw(path)[0] == [make_row()]


def test_prepare_can_download_new_raw_without_rejected_output(tmp_path):
    def opener(url, *, timeout):
        return io.BytesIO(json.dumps({"rows": [{"row": make_row()}], "num_rows_total": 1}).encode())

    output = tmp_path / "filtered.json"
    summary = locbench.prepare_locbench_dataset(
        raw_path=tmp_path / "raw.json",
        output_path=output,
        filter_config=locbench.LocBenchFilterConfig(),
        dataset="test/source",
        config_name="mini",
        split="validation",
        endpoint="https://example.invalid/rows",
        opener=opener,
    )
    result = json.loads(output.read_text())
    assert summary["kept_count"] == 1
    assert result["source"]["dataset"] == "test/source"
    assert result["source"]["config"] == "mini"
    assert result["source"]["split"] == "validation"
    assert len(list(tmp_path.iterdir())) == 2


@pytest.mark.parametrize("write_rejected", [True, False])
def test_prepare_locbench_script_forwards_top_level_parameters_offline(
    tmp_path, monkeypatch, capsys, write_rejected
):
    script = Path(__file__).resolve().parents[3] / "scripts" / "prepare_locbench.py"
    spec = importlib.util.spec_from_file_location("prepare_locbench_under_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    raw = tmp_path / "local.json"
    raw.write_text(
        json.dumps(
            [
                make_row(
                    problem_statement="Traceback (most recent call last)\n" + "details " * 30,
                    patch="+++ b/pkg/cache.py",
                )
            ]
        )
    )
    output, rejected = tmp_path / "out.json", tmp_path / "rejected.json"
    overrides = {
        "RAW_PATH": str(raw),
        "OUTPUT": str(output),
        "REJECTED_OUTPUT": str(rejected) if write_rejected else "",
        "DATASET": "fixture/source",
        "DATASET_CONFIG": "custom",
        "SPLIT": "validation",
        "MIN_PROD_FILES": 1,
        "MIN_EDIT_FUNCTIONS": 1,
        "MIN_PROD_DIRS": 1,
        "EXCLUDE_TRACEBACK": False,
        "EXCLUDE_PR_SUMMARY": False,
        "EXCLUDE_PASTED_TARGET_DEF": False,
        "MAX_PROBLEM_CHARS": 1000,
        "MIN_PROBLEM_CHARS": 100,
        "ALLOWED_REPOS": ("org/project",),
        "MAX_PER_REPO": 2,
        "CATEGORIES": ("Performance Issue",),
    }
    for key, value in overrides.items():
        monkeypatch.setattr(module, key, value)
    original = locbench.prepare_locbench_dataset
    calls = []

    def prepare(**kwargs):
        calls.append(kwargs)
        kwargs["opener"] = lambda *a, **kw: pytest.fail("script must reuse local raw")
        return original(**kwargs)

    monkeypatch.setattr(locbench, "prepare_locbench_dataset", prepare)
    assert module.main() == 0
    assert len(calls) == 1
    forwarded = calls[0]
    assert forwarded["dataset"] == "fixture/source"
    assert forwarded["config_name"] == "custom"
    assert forwarded["split"] == "validation"
    assert forwarded["endpoint"] == module.ENDPOINT
    assert forwarded["page_size"] == module.PAGE_SIZE
    assert forwarded["timeout"] == module.TIMEOUT
    assert forwarded["max_retries"] == module.MAX_RETRIES
    assert forwarded["overwrite_raw"] is module.OVERWRITE_RAW
    result = json.loads(output.read_text())
    assert result["summary"]["kept_count"] == 1
    assert result["filter_config"] == {
        "categories": ["Performance Issue"],
        "min_prod_files": 1,
        "min_edit_functions": 1,
        "min_prod_dirs": 1,
        "exclude_traceback": False,
        "exclude_pr_summary": False,
        "min_problem_chars": 100,
        "max_problem_chars": 1000,
        "exclude_pasted_target_def": False,
        "allowed_repos": ["org/project"],
        "max_per_repo": 2,
    }
    assert rejected.exists() is write_rejected
    printed = capsys.readouterr().out
    assert str(output) in printed and "funnel" in printed and "repo_counts" in printed


def test_download_validates_records_before_replacing_old_cache(tmp_path):
    path = tmp_path / "raw.json"
    original = json.dumps([make_row()]).encode()
    path.write_bytes(original)

    def opener(url, *, timeout):
        return io.BytesIO(b'{"rows": [{"row": {}}], "num_rows_total": 1}')

    with pytest.raises(ValueError, match="instance_id"):
        locbench.download_locbench_raw(path, overwrite=True, opener=opener)
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("indices", [(0, 0), (0, 2), (0, True)])
def test_download_rejects_repeated_or_skipped_page_indices(tmp_path, indices):
    path = tmp_path / "raw.json"
    original = json.dumps([make_row()]).encode()
    path.write_bytes(original)
    pages = iter(indices)

    def opener(url, *, timeout):
        index = next(pages)
        return io.BytesIO(
            json.dumps(
                {"num_rows_total": 2, "rows": [{"row_idx": index, "row": make_row(str(index))}]}
            ).encode()
        )

    with pytest.raises(ValueError, match="row_idx"):
        locbench.download_locbench_raw(path, page_size=1, overwrite=True, opener=opener)
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085"])
def test_jsonl_preserves_unicode_line_characters_inside_strings(tmp_path, separator):
    path = tmp_path / "unicode.jsonl"
    records = [make_row("one", problem_statement=f"first{separator}second"), make_row("two")]
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in records), encoding="utf-8"
    )
    assert locbench.load_locbench_raw(path)[0] == records
