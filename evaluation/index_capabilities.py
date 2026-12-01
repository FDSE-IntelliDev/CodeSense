"""Read-only language requirements for evaluation index reuse."""

from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath


def required_languages_by_key(
    records: Sequence[Mapping[str, object]],
) -> dict[tuple[str, str | None], tuple[str, ...]]:
    """Aggregate the selected stream once, before any shared project is opened."""
    grouped: dict[tuple[str, str | None], set[str]] = {}
    extensions = {".java": "java", ".py": "python"}
    for record in records:
        repo = str(record.get("repo") or "").strip()
        commit = record.get("base_commit")
        revision = commit.strip() or None if isinstance(commit, str) else None
        languages = grouped.setdefault((repo, revision), set())
        for field in ("answer", "trace_answer", "candidate_answers"):
            locations = record.get(field, ())
            if not isinstance(locations, Sequence) or isinstance(locations, (str, bytes)):
                continue
            for location in locations:
                if not isinstance(location, Mapping):
                    continue
                path = str(location.get("file") or "").replace("\\", "/")
                language = extensions.get(PurePosixPath(path).suffix.lower())
                if language:
                    languages.add(language)
    return {key: tuple(sorted(languages)) for key, languages in grouped.items()}


def index_supports_languages(
    meta: object, required: Sequence[str], versions: Sequence[tuple[str, str]]
) -> bool:
    """Missing capability evidence invalidates Python caches while old Java stays readable."""
    available = {name.strip() for name in str(getattr(meta, "language", "")).split(",")}
    if not set(required) <= available:
        return False
    saved = dict(getattr(meta, "parser_versions", ()) or ())
    return all(saved.get(name) == version for name, version in versions)
