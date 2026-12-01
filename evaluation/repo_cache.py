"""Shared repository checkout cache for the evaluation pipeline.

Both the miner and the evaluator need a working tree pinned to a specific
``base_commit``. Clones are cached under ``evaluation/projects`` and named
``{owner}__{repo}__{commit}`` so two revisions of one repository never share
(and overwrite) a single working tree.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

__all__ = ["DEFAULT_PROJECTS_DIR", "resolve_pinned_repo", "resolve_repo"]

#: Repository root is the parent of this package directory.
_REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PROJECTS_DIR = _REPO_ROOT / "evaluation" / "projects"

_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def resolve_repo(
    repo: str,
    base_commit: str | None = None,
    projects_dir: Path = DEFAULT_PROJECTS_DIR,
    *,
    manual_paths: Mapping[str, str] | None = None,
    run: Callable[..., object] = subprocess.run,
) -> Path:
    """Return a working tree for ``repo`` pinned to ``base_commit``.

    A manual path wins and is never checked out (moving a user-managed HEAD is
    destructive). Otherwise a commit-specific cached clone under
    ``projects_dir`` is reused as-is; when absent the repository is cloned -- in
    full when a commit is required, shallow otherwise. The directory name carries
    the commit so distinct revisions stay isolated without repeated Git work.
    """
    manual = (manual_paths or {}).get(repo)
    if manual:
        path = Path(manual).expanduser().resolve()
        if not path.is_dir():
            raise NotADirectoryError(path)
        return path
    if not _REPOSITORY.fullmatch(repo):
        raise ValueError(f"invalid GitHub repository name: {repo!r}")

    projects_dir.mkdir(parents=True, exist_ok=True)
    name = repo.replace("/", "__")
    if base_commit:
        name = f"{name}__{base_commit}"
    target = projects_dir / name
    url = f"https://github.com/{repo}.git"
    if target.is_dir():
        return target.resolve()
    if base_commit:
        # A shallow clone of the default branch cannot reach an arbitrary
        # commit, so clone in full and then check the exact revision out.
        run(["git", "clone", url, str(target)], check=True)
        run(["git", "-C", str(target), "checkout", base_commit], check=True)
    else:
        run(["git", "clone", "--depth", "1", url, str(target)], check=True)
    if not target.is_dir():
        raise RuntimeError(f"git clone did not create {target}")
    return target.resolve()


def resolve_pinned_repo(
    repo: str, base_commit: str, projects_dir: Path = DEFAULT_PROJECTS_DIR / "taskflow"
) -> Path:
    """Fetch one revision into an isolated, verified worktree."""
    from tempfile import TemporaryDirectory

    if not _REPOSITORY.fullmatch(repo) or not re.fullmatch(r"[0-9a-fA-F]{40}", base_commit):
        raise ValueError("expected an owner/repo name and a full commit hash")
    projects_dir.mkdir(parents=True, exist_ok=True)
    target = projects_dir / f"{repo.replace('/', '__')}__{base_commit}"

    def git(root: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    def verify(root: Path) -> None:
        if (
            root.is_symlink()
            or not (root / ".git").is_dir()
            or git(root, "rev-parse", "HEAD") != base_commit.lower()
            or git(root, "status", "--porcelain", "--untracked-files=all")
        ):
            raise ValueError(f"checkout does not match clean baseline {repo}@{base_commit}")

    if not target.exists():
        # Publish only after checkout and verification, so failed fetches remain retryable.
        with TemporaryDirectory(prefix=".fetch-", dir=projects_dir) as staging:
            worktree = Path(staging) / "checkout"
            worktree.mkdir()
            git(worktree, "init", "--quiet")
            git(
                worktree,
                "fetch",
                "--quiet",
                "--depth=1",
                f"https://github.com/{repo}.git",
                base_commit,
            )
            git(worktree, "checkout", "--quiet", "--detach", "FETCH_HEAD")
            verify(worktree)
            try:
                worktree.rename(target)
            except OSError:
                if not target.exists():
                    raise
    verify(target)
    return target.resolve()
