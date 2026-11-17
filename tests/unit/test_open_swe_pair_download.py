"""The paired-trace downloader must keep only Java tasks with both outcomes."""

import json
from collections import defaultdict

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from evaluation.trace_adapters import open_swe_pairs
from evaluation.trace_adapters.open_swe_pairs import download_pairs, select_v1_parquet_files


def test_download_pairs_keeps_all_success_and_failure_trajectories(tmp_path):
    source = tmp_path / "traces.parquet"
    rows = [
        ("source/A", "same", "java", "success", 1),
        ("source/A", "same", "java", "failure", 0),
        ("source/A", "same", "java", "another-success", 1),
        ("source/B", "same", "java", "other-source-only", 0),
        ("source/A", "unknown", "java", "unknown", -1),
        ("source/A", "solo", "java", "solo-success", 1),
        ("source/A", "not-java", "python", "python-failure", 0),
        ("source/A", "not-java", "python", "python-success", 1),
    ]
    table = pa.table(
        {
            "hf_dataset_name": [r[0] for r in rows],
            "instance_id": [r[1] for r in rows],
            "language": [r[2] for r in rows],
            "trajectory_id": [r[3] for r in rows],
            "resolved": [r[4] for r in rows],
            "messages": [[{"role": "assistant", "content": r[3]}] for r in rows],
        }
    )
    pq.write_table(table, source, row_group_size=2)

    output = tmp_path / "pairs.jsonl"
    stats = download_pairs([str(source)], output, revision="test-sha")

    saved = [json.loads(line) for line in output.read_text().splitlines()]
    assert {row["trajectory_id"] for row in saved} == {
        "success",
        "failure",
        "another-success",
    }
    assert all(row["messages"] for row in saved)
    assert stats == {"pairs": 1, "trajectories": 3}
    manifest = json.loads(output.with_suffix(".manifest.json").read_text())
    assert manifest["revision"] == "test-sha"
    assert manifest["pairs"] == 1
    assert manifest["trajectories"] == 3


def test_download_pairs_limit_is_deterministic(tmp_path):
    source = tmp_path / "traces.parquet"
    table = pa.table(
        {
            "hf_dataset_name": ["source/A"] * 4,
            "instance_id": ["b", "a", "b", "a"],
            "language": ["java"] * 4,
            "trajectory_id": ["b-1", "a-1", "b-0", "a-0"],
            "resolved": [1, 1, 0, 0],
            "messages": [[{"role": "assistant"}]] * 4,
        }
    )
    pq.write_table(table, source, row_group_size=2)
    output = tmp_path / "pairs.jsonl"

    download_pairs([str(source)], output, revision="test-sha", max_pairs=1)

    saved = [json.loads(line) for line in output.read_text().splitlines()]
    assert {row["trajectory_id"] for row in saved} == {"a-1", "a-0"}


def test_v1_file_selection_excludes_other_releases():
    paths = [
        "data/openhands/minimax_m25/rebench/a.parquet",
        "data/sweagent/qwen35_122b/scale/b.parquet",
        "data/openhands/qwen38_flash_next/rebench/c.parquet",
        "data/openhands/minimax_m25/rebench/nested/d.parquet",
    ]
    assert select_v1_parquet_files(paths) == paths[:2]


def test_completed_shard_survives_later_read_failure(tmp_path, monkeypatch):
    paths = []
    for index in range(2):
        source = tmp_path / f"{index}.parquet"
        table = pa.table(
            {
                "hf_dataset_name": ["source/A"],
                "instance_id": ["case"],
                "language": ["java"],
                "trajectory_id": [f"trace-{index}"],
                "resolved": [index],
                "messages": [[{"role": "assistant", "content": "search"}]],
            }
        )
        pq.write_table(table, source)
        paths.append(str(source))

    real_parquet_file = pq.ParquetFile
    calls = defaultdict(int)

    def fail_second_read(path):
        calls[path] += 1
        if path == paths[1] and calls[path] == 2:
            raise OSError("remote read failed")
        return real_parquet_file(path)

    output = tmp_path / "pairs.jsonl"
    monkeypatch.setattr(open_swe_pairs.pq, "ParquetFile", fail_second_read)
    with pytest.raises(OSError, match="remote read failed"):
        download_pairs(paths, output, revision="test-sha")

    assert (tmp_path / "pairs.parts" / "part-0000.jsonl").is_file()
    monkeypatch.setattr(open_swe_pairs.pq, "ParquetFile", real_parquet_file)
    stats = download_pairs(paths, output, revision="test-sha")
    assert stats == {"pairs": 1, "trajectories": 2}
    assert len(output.read_text().splitlines()) == 2


def test_completed_metadata_scan_survives_later_failure(tmp_path, monkeypatch):
    paths = []
    for index in range(2):
        source = tmp_path / f"{index}.parquet"
        pq.write_table(
            pa.table(
                {
                    "hf_dataset_name": ["source/A"],
                    "instance_id": ["case"],
                    "language": ["java"],
                    "trajectory_id": [f"trace-{index}"],
                    "resolved": [index],
                    "messages": [[{"role": "assistant", "content": "search"}]],
                }
            ),
            source,
        )
        paths.append(str(source))

    real_parquet_file = pq.ParquetFile

    def fail_second_shard(path):
        if path == paths[1]:
            raise OSError("metadata read failed")
        return real_parquet_file(path)

    output = tmp_path / "pairs.jsonl"
    monkeypatch.setattr(open_swe_pairs.pq, "ParquetFile", fail_second_shard)
    with pytest.raises(OSError, match="metadata read failed"):
        download_pairs(paths, output, revision="test-sha")
    assert (tmp_path / "pairs.parts" / "meta-0000.json").is_file()

    calls = defaultdict(int)

    def count_reopened_files(path):
        calls[path] += 1
        return real_parquet_file(path)

    monkeypatch.setattr(open_swe_pairs.pq, "ParquetFile", count_reopened_files)
    assert download_pairs(paths, output, revision="test-sha") == {"pairs": 1, "trajectories": 2}
    assert calls[paths[0]] == 1  # full trace read only; metadata came from the cache
