"""Scope changes feed the existing scanners without changing their facts."""

from codesense.indexing import build_index
from codesense.lang import RelationBatch
from codesense.source.models import SourcePolicy
from tests.unit.indexing.test_scan_hooks import HookAdapter


class ScopedAdapter(HookAdapter):
    def derive_graph(self, context):
        self.context = context
        return RelationBatch()


def test_scope_changes_input_only_and_scans_each_file_once(tmp_path):
    (tmp_path / "vendor").mkdir()
    (tmp_path / "main.hook").write_text("source")
    (tmp_path / "vendor/dependency.hook").write_text("source")
    (tmp_path / ".gitignore").write_text("!vendor/\n")
    adapter = ScopedAdapter()
    result = build_index(
        tmp_path, languages=[adapter], source_policy=SourcePolicy(submodules="local")
    )
    assert set(adapter.scans) == {"main.hook", "vendor/dependency.hook"}
    assert result.stats.files == 2
    assert result.payload["source_scope"]["policy_version"] == "source-scope:2"


def test_same_selected_files_keep_all_index_facts(tmp_path):
    (tmp_path / "main.hook").write_text("source")
    first = build_index(
        tmp_path, languages=[ScopedAdapter()], source_policy=SourcePolicy(submodules="local")
    )
    (tmp_path / ".gitignore").write_text("unrelated.txt\n")
    second = build_index(
        tmp_path, languages=[ScopedAdapter()], source_policy=SourcePolicy(submodules="local")
    )
    assert first.stats == second.stats
    assert first.sentences == second.sentences
    for key in ("symbols", "postings", "edges", "scan_diagnostics", "declaration_count"):
        assert first.payload[key] == second.payload[key]


def test_internal_custom_output_excluded(tmp_path):
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "main.hook").write_text("source")
    (tmp_path / "artifacts/old.hook").write_text("source")
    adapter = ScopedAdapter()
    build_index(
        tmp_path,
        languages=[adapter],
        excluded_roots=(tmp_path / "artifacts",),
        source_policy=SourcePolicy(submodules="local"),
    )
    assert set(adapter.scans) == {"main.hook"}
