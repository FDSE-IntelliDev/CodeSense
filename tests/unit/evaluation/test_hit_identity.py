import json
import subprocess

import pytest

from evaluation.hit_identity import PythonHitIdentityResolver, RevisionMismatchError

SOURCE = """class Outer:
    class Inner:
        @classmethod
        @cache
        async def f(cls):
            def nested(): pass
            return nested()
"""


def hit(line=5, **kw):
    return {"file": "a.py", "kind": "method", "name": "f", "line": line, **kw}


def test_snapshot_identity(tmp_path):
    (tmp_path / "a.py").write_text(SOURCE)
    r = PythonHitIdentityResolver(tmp_path, source_mode="verified_snapshot")
    items = [
        hit(3),
        hit(4),
        hit(),
        hit(2, name="Inner", kind="class"),
        hit(6, name="nested"),
        hit(7),
        hit(True),
        hit(container="A"),
        hit(qualified_name="X.f"),
    ]
    out = r.resolve_hits(items)
    assert "qualified_name" not in items[0]
    assert [h.get("qualified_name") for h in out.hits] == ["Outer.Inner.f"] * 3 + [
        "Outer.Inner",
        "Outer.Inner.f.nested",
        None,
        None,
        "A.f",
        "X.f",
    ]
    assert out.stats["ast_decorator_line"] == 2
    assert [h["identity_resolution"]["source_verified"] for h in out.hits] == [True] * 5 + [
        False
    ] * 4
    for k in ("field", "property", "file", "import", "variable", "constant"):
        assert r.resolve_hits([hit(kind=k)]).stats["skipped_kind_or_language"] == 1
    r._cache["a.py"].by_def_line[5, "f", "callable"] = ("X.f", "Y.f")
    assert r.resolve_hits([hit()]).stats["ambiguous"] == 1


def test_boundaries(tmp_path):
    (tmp_path / "bad.py").write_text("def !")
    (tmp_path / "escape.py").symlink_to(tmp_path.parent / "a.py")
    r = PythonHitIdentityResolver(tmp_path, source_mode="verified_snapshot")
    result = r.resolve_hits(
        [hit(file=p) for p in ("../x.py", "/a.py", "D:/a.py", "escape.py", "bad.py", "missing.py")]
    )
    assert result.stats["invalid_path"] == 4
    assert result.stats["parse_error"] == result.stats["missing_file"] == 1
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"state": "partial", "base_commit": "a" * 40}))
    with pytest.raises(RevisionMismatchError):
        PythonHitIdentityResolver(
            tmp_path,
            expected_commit="a" * 40,
            source_mode="verified_snapshot",
            snapshot_manifest=manifest,
            verify_on_init=True,
        )


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def checkout(root):
    root.mkdir(exist_ok=True)
    git(root, "init", "-q")
    (root / "a.py").write_text(SOURCE)
    git(root, "add", "a.py")
    git(root, "-c", "user.name=test", "-c", "user.email=a@b.c", "commit", "-qm", "fixture")
    return git(root, "rev-parse", "HEAD")


def test_dirty_checkout(tmp_path):
    commit = checkout(tmp_path)
    (tmp_path / "a.py").write_text("\n" * 10 + SOURCE)
    r = PythonHitIdentityResolver(tmp_path, expected_commit=commit)
    assert r.resolve_hits([hit()]).hits[0]["qualified_name"] == "Outer.Inner.f"
    for mode, rev in (("git_worktree", commit), ("git_blob", "a" * 40)):
        with pytest.raises(RevisionMismatchError):
            PythonHitIdentityResolver(
                tmp_path, expected_commit=rev, source_mode=mode, verify_on_init=True
            )
