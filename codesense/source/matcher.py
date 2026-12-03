"""Pure Git-ignore matching, with independently owned repository rule domains."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from pathspec.gitignore import GitIgnoreSpec
from pathspec.pattern import Pattern
from pathspec.patterns.gitwildmatch import GitWildMatchPattern


@dataclass(frozen=True)
class GitRule:
    rule_id: int
    repository: Path
    base: Path
    text: str
    origin: str
    priority: int
    line_index: int
    pattern: GitWildMatchPattern = field(init=False, compare=False, repr=False)

    def __post_init__(self) -> None:
        """Compile once; all suppressed views reuse this same pattern."""
        object.__setattr__(self, "pattern", GitWildMatchPattern(self.text))


@dataclass(frozen=True)
class RuleMatchEvidence:
    rule_id: int
    repository: Path
    candidate_path: str
    is_dir: bool
    ignored: bool


class ScopedPattern(Pattern):
    """Convert coordinates without changing native match evidence or regexes."""

    def __init__(self, root: Path, rule: GitRule) -> None:
        super().__init__(rule.pattern.include)
        self.root, self.rule = root, rule

    def match_file(self, file: str):
        try:
            relative = (self.root / file).relative_to(self.rule.base).as_posix()
        except ValueError:
            return None
        if relative == ".":
            return None
        return self.rule.pattern.match_file(relative + ("/" if file.endswith("/") else ""))


class GitRuleMatcher:
    """Cache native views, then let the deepest matching repository decide."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.rules: dict[int, GitRule] = {}
        self._domains: dict[Path, list[GitRule]] = {}
        self._dirty_domains: set[Path] = set()
        self._views: dict[tuple[Path, frozenset[int]], tuple[GitIgnoreSpec, tuple[int, ...]]] = {}

    def clear_views(self) -> None:
        """Invalidate filtered specs when their inputs change."""
        self._views.clear()

    def add(self, rule: GitRule) -> None:
        """Retain deterministic source ordering independently of load order."""
        self.rules[rule.rule_id] = rule
        domain = self._domains.setdefault(rule.repository, [])
        domain.append(rule)
        self._dirty_domains.add(rule.repository)
        self.clear_views()

    def check(
        self, path: str, *, is_dir: bool, suppressed: frozenset[int] = frozenset()
    ) -> RuleMatchEvidence | None:
        """Walk only path ancestors; never enumerate unrelated repositories."""
        absolute = self.root / path
        candidate = path.rstrip("/") + ("/" if is_dir else "")
        result = None
        for repository in reversed((absolute, *absolute.parents)):
            if repository not in self._domains:
                continue
            if repository in self._dirty_domains:
                self._domains[repository].sort(
                    key=lambda r: (r.priority, len(r.base.parts), r.origin, r.line_index)
                )
                self._dirty_domains.remove(repository)
            key = (repository, suppressed)
            if key not in self._views:
                rules = [r for r in self._domains[repository] if r.rule_id not in suppressed]
                self._views[key] = (
                    GitIgnoreSpec([ScopedPattern(self.root, r) for r in rules]),
                    tuple(r.rule_id for r in rules),
                )
            spec, rule_ids = self._views[key]
            match = spec.check_file(candidate)
            if match.include is not None:
                result = RuleMatchEvidence(
                    rule_ids[match.index], repository, path, is_dir, match.include
                )
        return result
