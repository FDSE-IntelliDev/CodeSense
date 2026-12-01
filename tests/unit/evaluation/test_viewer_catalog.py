"""Discovery is read-only, cached, and confined to the selected report roots."""

import json

import pytest

from tests.unit.evaluation.test_evaluation_compare_viewer import _case, _report


def test_catalog_lists_and_compares_ultra_results_not_declared_in_config(tmp_path):
    from evaluation.viewer.catalog import ReportCatalog

    case = _case("q")
    base = case["evaluation"]["routes"].pop("search")
    case["evaluation"]["routes"] = {"codegen": base, "ultra-codegen": dict(base)}
    _report(tmp_path / "ultra.json", [case], routes=["codegen"])
    _report(tmp_path / "baseline.json", [_case("q")])
    catalog = ReportCatalog({"CodeSense": tmp_path})

    reports = catalog.refresh()["reports"]
    ultra = next(item for item in reports if item["path"] == "ultra.json")
    assert ultra["routes"] == ["codegen", "ultra-codegen"]
    rows = catalog.load([item["id"] for item in reports], "compare")["snapshot"]["records"][0][
        "results"
    ]
    ultra_row = next(row for row in rows if row["route"] == "ultra-codegen")
    assert ultra_row["status"] == "completed"
    assert ultra_row["result"]["metrics"]["file_recall"] == 1.0


def test_discovers_only_reports_with_unique_ids_and_caches_unchanged_files(tmp_path, monkeypatch):
    from evaluation.viewer.catalog import ReportCatalog

    a, b = tmp_path / "claude", tmp_path / "other"
    a.mkdir()
    b.mkdir()
    _report(a / "same.json", [_case("q")])
    _report(b / "same.json", [_case("q")])
    (a / "log.json").write_text('{"argv": []}')
    (a / "query.jsonl").write_text("{}\n")
    (a / "raw").mkdir()
    _report(a / "raw" / "hidden.json", [_case("q")])
    (a / ".private").mkdir()
    _report(a / ".private" / "hidden.json", [_case("q")])
    catalog = ReportCatalog({"Claude": a, "Other": b, "Missing": tmp_path / "missing"})
    first = catalog.refresh()["reports"]
    assert {(item["source"], item["path"]) for item in first} == {
        ("Claude", "same.json"),
        ("Other", "same.json"),
    }
    assert len({item["id"] for item in first}) == 2
    assert all(item["query_count"] == 1 and item["routes"] == ["search"] for item in first)
    monkeypatch.setattr(catalog, "_read_stable", lambda *a: pytest.fail("unchanged file reread"))
    assert catalog.refresh()["reports"] == first


def test_selected_load_refresh_and_partial_writes_do_not_recompute_metrics(tmp_path):
    from evaluation.viewer.catalog import ReportCatalog

    report = _report(tmp_path / "report.json", [_case("q", score=0.37)])
    catalog = ReportCatalog({"Test": tmp_path})
    ident = catalog.refresh()["reports"][0]["id"]
    loaded = catalog.load([ident], "single")
    assert (
        loaded["snapshot"]["records"][0]["evaluation"]["routes"]["search"]["metrics"]["file_recall"]
        == 0.37
    )
    report.write_text('{"cases":')
    with pytest.raises(ValueError):
        catalog.load([ident], "single")
    assert catalog.refresh()["reports"] == []
    _report(report, [_case("q", score=0.81)])
    assert catalog.refresh()["reports"][0]["id"] == ident
    report.unlink()
    with pytest.raises(ValueError):
        catalog.load([ident], "single")


def test_load_rejects_paths_wrong_counts_and_symlinks_even_after_discovery(tmp_path):
    from evaluation.viewer.catalog import ReportCatalog

    root = tmp_path / "reports"
    root.mkdir()
    target = _report(root / "report.json", [_case("q")])
    outside = _report(tmp_path / "secret.json", [_case("secret")])
    (root / "escape.json").symlink_to(outside)
    catalog = ReportCatalog({"Test": root})
    listed = catalog.refresh()["reports"]
    assert len(listed) == 1
    ident = listed[0]["id"]
    for ids, mode in [
        ([str(outside)], "single"),
        (["../secret.json"], "single"),
        ([], "single"),
        ([ident], "compare"),
        ([ident, ident], "compare"),
    ]:
        with pytest.raises(ValueError):
            catalog.load(ids, mode)
    target.unlink()
    target.symlink_to(outside)
    with pytest.raises(ValueError):
        catalog.load([ident], "single")
    assert catalog.refresh()["reports"] == []


def test_parent_symlink_replacement_is_rejected(tmp_path):
    from evaluation.viewer.catalog import ReportCatalog

    root = tmp_path / "root"
    folder = root / "nested"
    folder.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    _report(folder / "report.json", [_case("q")])
    _report(outside / "report.json", [_case("secret")])
    catalog = ReportCatalog({"Test": root})
    ident = catalog.refresh()["reports"][0]["id"]
    folder.rename(root / "previous")
    folder.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        catalog.load([ident], "single")


def test_legacy_without_query_id_is_single_only_and_compare_uses_snapshots(tmp_path):
    from evaluation.viewer.catalog import ReportCatalog

    _report(tmp_path / "legacy.json", [_case(None)])
    _report(tmp_path / "modern.json", [_case("q")])
    catalog = ReportCatalog({"Test": tmp_path})
    items = catalog.refresh()["reports"]
    legacy = next(item["id"] for item in items if item["path"] == "legacy.json")
    assert catalog.load([legacy], "single")["mode"] == "single"
    with pytest.raises(ValueError, match="query_id"):
        catalog.load([item["id"] for item in items], "compare")
    _report(tmp_path / "legacy.json", [_case("q", score=0.3)])
    result = catalog.load([item["id"] for item in items], "compare")
    assert len(result["snapshot"]["records"]) == 1
    assert len(result["snapshot"]["records"][0]["results"]) == 2
    assert json.dumps(result)  # Plain JSON snapshot, no file handles/callables.
