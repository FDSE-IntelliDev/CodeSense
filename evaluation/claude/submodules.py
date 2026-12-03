"""Pinned submodule addresses and cloning; never check out or execute project code."""

from __future__ import annotations

import os
import posixpath
import re
import subprocess
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .models import ClaudeError


def transport_options() -> tuple[str, ...]:
    """Disable hooks and arbitrary remote helpers while keeping normal Git authentication."""
    return (
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "protocol.allow=never",
        "-c",
        "protocol.https.allow=always",
        "-c",
        "protocol.http.allow=always",
        "-c",
        "protocol.ssh.allow=always",
        "-c",
        "protocol.git.allow=always",
        "-c",
        "protocol.file.allow=never",
        "-c",
        "protocol.ext.allow=never",
    )


def resolve_module_url(raw: str, parent: str) -> str:
    """Resolve relative URLs with Git's repository-as-directory semantics."""
    try:
        if raw.startswith(("./", "../")):
            parsed = urlsplit(parent)
            if "://" in parent:
                raw = urlunsplit(
                    (
                        parsed.scheme,
                        parsed.netloc,
                        posixpath.normpath(f"{parsed.path}/{raw}"),
                        "",
                        "",
                    )
                )
            elif ":" in parent:
                host, path = parent.split(":", 1)
                raw = f"{host}:{posixpath.normpath(f'{path}/{raw}')}"
            else:
                raise ValueError("relative module URL has no remote base")
        parsed = urlsplit(raw)
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*::", raw):
            raise ValueError("remote helpers are not allowed")
        if parsed.scheme in {"https", "http", "ssh", "git"}:
            if not parsed.hostname:
                raise ValueError("network module URL has no hostname")
            _ = parsed.port
        elif not (
            re.match(r"^(?:[^/@:\s]+@)?[^/:\s]+:(?!//).+", raw)
            and parsed.scheme not in {"file", "ext"}
            and len(parsed.scheme) != 1
        ):
            raise ValueError("only network Git transports are allowed")
        return raw
    except ValueError as error:
        raise ClaudeError(
            "snapshot_unsupported_content", f"invalid submodule URL: {error}"
        ) from error


def clone_submodule(url: str, destination: Path, timeout: float) -> None:
    """Clone object history only; all source materialization uses tracked Git blobs."""
    resolve_module_url(url, url)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    subprocess.run(
        ["git", *transport_options(), "clone", "--no-checkout", "--", url, str(destination)],
        check=True,
        capture_output=True,
        timeout=timeout,
        env=env,
    )


def read_submodule_urls(source: Path, paths: Sequence[str], timeout: float) -> dict[str, str]:
    """Parse only the already-exported version of .gitmodules, with includes disabled."""
    if not paths:
        return {}
    requested = set(paths)
    modules = source / ".gitmodules"
    if not modules.is_file() or modules.is_symlink():
        raise ClaudeError("snapshot_unsupported_content", "gitlinks require a regular .gitmodules")
    result = subprocess.run(
        [
            "git",
            "config",
            "--no-includes",
            "--null",
            "--file",
            str(modules),
            "--get-regexp",
            r"^submodule\..*\.(path|url)$",
        ],
        check=False,
        capture_output=True,
        timeout=timeout,
    )
    if result.returncode not in (0, 1):
        raise ClaudeError("snapshot_unsupported_content", "cannot parse committed .gitmodules")
    sections: dict[str, dict[str, str]] = {}
    for entry in result.stdout.decode("utf-8").split("\0"):
        if not entry:
            continue
        key, value = entry.split("\n", 1)
        name, field = key.rsplit(".", 1)
        sections.setdefault(name, {})[field] = value
    urls = {}
    for fields in sections.values():
        path = fields.get("path")
        if path in requested:
            if path in urls or not fields.get("url"):
                raise ClaudeError(
                    "snapshot_unsupported_content", f"ambiguous or absent module URL: {path}"
                )
            urls[path] = fields["url"]
    if requested != urls.keys():
        raise ClaudeError("snapshot_unsupported_content", "gitlink has no matching .gitmodules URL")
    return urls
