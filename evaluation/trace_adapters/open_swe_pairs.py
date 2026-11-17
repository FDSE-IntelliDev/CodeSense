"""Acquire Java Open-SWE-Traces tasks with successful and failed rollouts."""

import json
import logging
import os
import tempfile
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path

import pyarrow.parquet as pq

REPO_ID = "nvidia/Open-SWE-Traces"
_V1_MODELS = {"minimax_m25", "qwen35_122b"}
_V1_HARNESSES = {"openhands", "sweagent"}
_META_COLUMNS = ["hf_dataset_name", "instance_id", "language", "resolved"]
_LOG = logging.getLogger(__name__)


def select_v1_parquet_files(paths: Iterable[str]) -> list[str]:
    """Select only the four harness/model combinations in the v1.0 config."""
    selected = []
    for path in paths:
        parts = path.split("/")
        if (
            len(parts) == 5
            and parts[0] == "data"
            and parts[1] in _V1_HARNESSES
            and parts[2] in _V1_MODELS
            and parts[-1].endswith(".parquet")
        ):
            selected.append(path)
    return sorted(selected)


def download_pairs(
    parquet_paths: Iterable[str],
    output: Path,
    *,
    revision: str,
    max_pairs: int | None = None,
    overwrite: bool = False,
) -> dict[str, int]:
    """Write complete raw records for Java tasks having both resolved=0 and 1.

    The first pass reads four small columns only. The second pass reads complete
    records only from row groups containing a selected task. Parquet row groups
    may contain unrelated rows; those are filtered before writing.
    """
    if max_pairs is not None and max_pairs <= 0:
        raise ValueError("max_pairs must be positive")
    output = Path(output)
    manifest = output.with_suffix(".manifest.json")
    if not overwrite and output.exists():
        raise FileExistsError(f"output already exists: {output}")

    paths = sorted(parquet_paths)
    if not paths:
        raise ValueError("no Parquet files selected")
    cache = output.with_suffix(".parts")
    selection_path = cache / "selection.json"
    params = {"revision": revision, "paths": paths, "max_pairs": max_pairs}
    cache.mkdir(parents=True, exist_ok=True)
    if selection_path.is_file():
        selection = json.loads(selection_path.read_text(encoding="utf-8"))
        if selection["params"] != params:
            raise ValueError(f"cached selection does not match this run: {selection_path}")
        _LOG.info("Reusing metadata selection from %s", selection_path)
    else:
        # Keep a two-bit outcome mask per task; the source disambiguates IDs.
        outcomes: dict[tuple[str, str], int] = defaultdict(int)
        groups: dict[str, list[tuple[int, set[tuple[str, str]]]]] = defaultdict(list)
        for path_index, path in enumerate(paths, 1):
            metadata_path = cache / f"meta-{path_index - 1:04d}.json"
            if metadata_path.is_file():
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                if metadata["path"] != path or metadata["revision"] != revision:
                    raise ValueError(f"cached metadata does not match this run: {metadata_path}")
                _LOG.info("Reusing metadata %d/%d", path_index, len(paths))
            else:
                parquet = pq.ParquetFile(path)
                scanned_groups = []
                for group_index in range(parquet.num_row_groups):
                    rows = []
                    metadata_rows = parquet.read_row_group(
                        group_index, columns=_META_COLUMNS
                    ).to_pylist()
                    for row in metadata_rows:
                        if str(row["language"]).lower() != "java" or row["resolved"] not in (0, 1):
                            continue
                        key = (row["hf_dataset_name"], row["instance_id"])
                        if all(key):
                            rows.append([*key, row["resolved"]])
                    if rows:
                        scanned_groups.append([group_index, rows])
                metadata = {"revision": revision, "path": path, "groups": scanned_groups}
                temporary_metadata = metadata_path.with_suffix(".tmp")
                temporary_metadata.write_text(json.dumps(metadata), encoding="utf-8")
                os.replace(temporary_metadata, metadata_path)
                _LOG.info("Scanned metadata %d/%d", path_index, len(paths))
            for group_index, rows in metadata["groups"]:
                keys = set()
                for source, instance_id, resolved in rows:
                    key = (source, instance_id)
                    outcomes[key] |= 1 << resolved
                    keys.add(key)
                groups[path].append((group_index, keys))
        selected = sorted(key for key, mask in outcomes.items() if mask == 3)
        if max_pairs is not None:
            selected = selected[:max_pairs]
        if not selected:
            raise ValueError("no Java tasks have both resolved=0 and resolved=1")
        selected_set = set(selected)
        relevant = {
            path: [index for index, keys in groups[path] if keys & selected_set] for path in paths
        }
        selection = {"params": params, "selected": selected, "relevant": relevant}
        temporary_selection = selection_path.with_suffix(".tmp")
        temporary_selection.write_text(json.dumps(selection), encoding="utf-8")
        os.replace(temporary_selection, selection_path)
        _LOG.info("Selected %d paired Java tasks", len(selected))

    selected_set = {tuple(key) for key in selection["selected"]}
    output.parent.mkdir(parents=True, exist_ok=True)
    # Publish one shard at a time. A remote timeout only retries the current
    # shard; completed shards and the metadata selection survive the failure.
    parts = []
    for path_index, path in enumerate(paths):
        relevant = selection["relevant"][path]
        if not relevant:
            continue
        part = cache / f"part-{path_index:04d}.jsonl"
        parts.append(part)
        if part.is_file():
            _LOG.info("Reusing completed shard %d/%d", path_index + 1, len(paths))
            continue
        temporary_part = part.with_suffix(".tmp")
        try:
            with temporary_part.open("w", encoding="utf-8") as temporary:
                parquet = pq.ParquetFile(path)
                for group_index in relevant:
                    # Convert small batches to Python; a whole trace row group
                    # can otherwise allocate several GB of nested objects.
                    for batch in parquet.iter_batches(batch_size=16, row_groups=[group_index]):
                        for row in batch.to_pylist():
                            key = (row["hf_dataset_name"], row["instance_id"])
                            if key not in selected_set or row["resolved"] not in (0, 1):
                                continue
                            temporary.write(json.dumps(row, ensure_ascii=False) + "\n")
            os.replace(temporary_part, part)
            _LOG.info("Saved shard %d/%d: %s", path_index + 1, len(paths), part)
        finally:
            temporary_part.unlink(missing_ok=True)

    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=output.parent, prefix=f".{output.name}.", delete=False
        ) as temporary:
            temporary_path = Path(temporary.name)
            count = 0
            for part in parts:
                with part.open(encoding="utf-8") as source:
                    for line in source:
                        temporary.write(line)
                        count += 1
        details = {
            "source": REPO_ID,
            "config": "v1.0",
            "revision": revision,
            "pairs": len(selected_set),
            "trajectories": count,
        }
        # Create the manifest before publishing the JSONL so interrupted runs
        # cannot leave a seemingly complete trace file behind.
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=output.parent, prefix=f".{manifest.name}.", delete=False
        ) as temporary_manifest:
            temporary_manifest.write(json.dumps(details, indent=2) + "\n")
        os.replace(temporary_manifest.name, manifest)
        os.replace(temporary_path, output)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return {"pairs": len(selected_set), "trajectories": count}


def download_from_hub(
    output: Path, *, revision: str = "main", max_pairs: int | None = None, overwrite: bool = False
) -> dict[str, int]:
    """Resolve a fixed Hub revision, then read only the v1.0 Parquet shards."""
    from huggingface_hub import HfApi

    api = HfApi()
    sha = api.dataset_info(REPO_ID, revision=revision).sha
    files = select_v1_parquet_files(api.list_repo_files(REPO_ID, repo_type="dataset", revision=sha))
    paths = [f"hf://datasets/{REPO_ID}@{sha}/{name}" for name in files]
    return download_pairs(paths, output, revision=sha, max_pairs=max_pairs, overwrite=overwrite)
