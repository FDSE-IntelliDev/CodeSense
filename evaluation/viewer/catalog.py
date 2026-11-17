"""Discover saved reports and load only allowlisted, stable regular files."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .comparison import compare_snapshots
from .reports import normalise_evaluation_report


def _signature(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size


@dataclass(frozen=True)
class _Report:
    root: Path
    source: str
    relative: Path
    signature: tuple[int, ...]
    summary: dict


class ReportCatalog:
    """Keep metadata only; no import-time discovery and no cached report bodies."""

    def __init__(self, roots: Mapping[str, Path]) -> None:
        self.roots = {name: Path(path).expanduser().resolve() for name, path in roots.items()}
        self._cache: dict[tuple[str, Path], tuple[tuple[int, ...], dict | None]] = {}
        self._entries: dict[str, _Report] = {}
        self._lock = threading.RLock()

    def _read_stable(self, entry: _Report) -> tuple[dict, tuple[int, ...]]:
        """Open each component relative to a pinned dirfd, never follow links.

        Resolving a path and checking it before open is insufficient: a file or
        parent could be swapped for a symlink between that check and the read.
        O_NOFOLLOW on every component closes that race within each trusted root.
        """
        directory = os.open(entry.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in entry.relative.parts[:-1]:
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                )
                os.close(directory)
                directory = child
            descriptor = os.open(
                entry.relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
            )
            with os.fdopen(descriptor, encoding="utf-8") as handle:
                before = os.fstat(handle.fileno())
                if not stat.S_ISREG(before.st_mode):
                    raise ValueError("report is not a regular file")
                raw = json.load(handle)
                signature = _signature(os.fstat(handle.fileno()))
                if signature != _signature(before):
                    raise ValueError("report changed during reading; retry after writing finishes")
            return normalise_evaluation_report(raw), signature
        finally:
            os.close(directory)

    def refresh(self) -> dict:
        """Rescan names/stats; validate only new or changed JSON candidates."""
        with self._lock:
            entries = {}
            active = set()
            for source, root in self.roots.items():
                if not root.is_dir() or root.is_symlink():
                    continue
                for parent, folders, files in os.walk(root, followlinks=False):
                    folders[:] = [
                        name
                        for name in folders
                        if not name.startswith(".")
                        and name != "raw"
                        and not (Path(parent) / name).is_symlink()
                    ]
                    for name in files:
                        if name.startswith(".") or Path(name).suffix.lower() != ".json":
                            continue
                        path = Path(parent) / name
                        relative = path.relative_to(root)
                        key = source, relative
                        try:
                            info = path.stat(follow_symlinks=False)
                            if not stat.S_ISREG(info.st_mode):
                                continue
                            signature = _signature(info)
                            active.add(key)
                            cached = self._cache.get(key)
                            if cached is None or cached[0] != signature:
                                snapshot, signature = self._read_stable(
                                    _Report(root, source, relative, signature, {})
                                )
                                ident = hashlib.sha256(
                                    f"{source}\0{relative.as_posix()}".encode()
                                ).hexdigest()
                                summary = {
                                    "id": ident,
                                    "source": source,
                                    "path": relative.as_posix(),
                                    "modified_at": datetime.fromtimestamp(
                                        signature[2] / 1e9, timezone.utc
                                    ).isoformat(),
                                    "size": signature[4],
                                    "mtime_ns": signature[2],
                                    "query_count": len(snapshot["records"]),
                                    "routes": snapshot["meta"].get("routes", []),
                                }
                                self._cache[key] = signature, summary
                            else:
                                summary = cached[1]
                            if summary is not None:
                                entries[summary["id"]] = _Report(
                                    root, source, relative, signature, summary
                                )
                        except (OSError, ValueError, UnicodeError):
                            # Logs, partial JSON and other non-report files stay
                            # out of the selector; a changed stat will retry them.
                            if key in active:
                                self._cache[key] = signature, None
            self._cache = {key: value for key, value in self._cache.items() if key in active}
            self._entries = entries
            order = {source: i for i, source in enumerate(self.roots)}
            return {
                "reports": sorted(
                    (entry.summary for entry in entries.values()),
                    key=lambda item: (order[item["source"]], -item["mtime_ns"], item["path"]),
                ),
                "sources": list(self.roots),
            }

    def load(self, ids: Sequence[str], mode: str) -> dict:
        """Read selected reports once; failures never mutate a previous snapshot."""
        if not isinstance(ids, (list, tuple)) or any(not isinstance(item, str) for item in ids):
            raise ValueError("ids must be a list of report IDs")
        if mode not in ("single", "compare") or len(set(ids)) != len(ids):
            raise ValueError("invalid mode or duplicate report IDs")
        if (mode == "single" and len(ids) != 1) or (mode == "compare" and len(ids) < 2):
            raise ValueError("single mode needs one report; compare mode needs at least two")
        with self._lock:
            if any(ident not in self._entries for ident in ids):
                raise ValueError("unknown report ID; refresh the report list")
            selected = [self._entries[ident] for ident in ids]
        snapshots = {}
        versions = []
        for entry in selected:
            try:
                snapshot, signature = self._read_stable(entry)
            except (OSError, ValueError, UnicodeError) as exc:
                raise ValueError(
                    f"{entry.source}/{entry.relative}: report unavailable, "
                    "deleted or still being written; refresh/retry"
                ) from exc
            label = f"{entry.source} / {entry.relative.as_posix()}"
            snapshots[label] = snapshot
            versions.append(
                {**entry.summary, "changed": signature != entry.signature, "mtime_ns": signature[2]}
            )
        snapshot = (
            next(iter(snapshots.values())) if mode == "single" else compare_snapshots(snapshots)
        )
        return {"mode": mode, "snapshot": snapshot, "selected": versions}
