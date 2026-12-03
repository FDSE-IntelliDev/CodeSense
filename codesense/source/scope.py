"""Explainable scope decisions with narrowly targeted traversal corridors."""

from __future__ import annotations

import fnmatch
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from pathspec.patterns.gitwildmatch import GitWildMatchPattern

from codesense.source.matcher import GitRule, GitRuleMatcher
from codesense.source.models import (
    RuleSource,
    SourceDecision,
    SourceDiagnostic,
    SourcePolicy,
    SourceSpec,
)

PROJECT_DEFAULT_IGNORED_DIRS = frozenset(
    (
        "vendor",
        "_vendor",
        "vendored",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".tox",
        ".nox",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".eggs",
        "site-packages",
        "build",
        "dist",
        "target",
        "generated",
        "test",
        "tests",
    )
)


@dataclass(frozen=True)
class _Rule:
    base: Path
    text: str
    origin: str
    pattern: GitWildMatchPattern
    priority: int = 20

    def matches(self, path: Path, is_dir: bool) -> bool:
        try:
            relative = path.relative_to(self.base).as_posix()
        except ValueError:
            return False
        if relative == ".":
            return False
        return self.pattern.match_file(relative + ("/" if is_dir else "")) is not None

    def corridor(self, path: Path) -> bool:
        """Only path-directed patterns can make a default-excluded ancestor traversable."""
        text = self.text.removeprefix("!").lstrip("/").rstrip("/")
        if "/" not in text:
            return False
        if any(character in text.split("/", 1)[0] for character in "*?["):
            return False
        try:
            parts = path.relative_to(self.base).parts
        except ValueError:
            return False
        target = text.split("/")
        # Prefix matching is conservative for **, but never grants inclusion.
        for actual, wanted in zip(parts, target, strict=False):
            if wanted == "**":
                return True
            if not fnmatch.fnmatchcase(actual, wanted):
                return False
        return len(parts) < len(target)


@dataclass(frozen=True)
class ReopenedRule:
    rule_id: int
    include_target: str


@dataclass(frozen=True)
class DirectoryState:
    decision: SourceDecision
    corridor_targets: tuple[str, ...] = ()
    reopened_rules: tuple[ReopenedRule, ...] = ()


class SourceScope:
    """Shared defaults are binding across languages; adapters can only narrow scope."""

    def __init__(
        self,
        root: Path,
        specs: Sequence[SourceSpec],
        policy: SourcePolicy,
        *,
        excluded_roots: Sequence[Path] = (),
    ) -> None:
        if not specs:
            raise ValueError("no source specs available; cannot index anything")
        self.root = root.resolve()
        self.specs = {spec.name: spec for spec in specs}
        self.policy = policy
        self._excluded_roots = tuple(
            resolved
            for path in excluded_roots
            if (resolved := path.resolve()) != self.root and resolved.is_relative_to(self.root)
        )
        self._logical_exclusions: dict[str, tuple[str, str]] = {}
        self.rules: list[_Rule] = []
        self.matcher = GitRuleMatcher(self.root)
        self._repositories: set[Path] = set()
        self.sources: list[RuleSource] = []
        self.includes = self._compile(policy.include, "include")
        self.excludes = self._compile(policy.exclude, "exclude")
        self._cache: dict[tuple[str, bool, str], DirectoryState] = {}

    @property
    def excluded(self) -> tuple[Path, ...]:
        """Physical output boundaries are read-only and independent of policy exclusions."""
        return self._excluded_roots

    def exclude_subtrees(
        self, paths: Sequence[str], *, reason: str, origin: str
    ) -> tuple[SourceDiagnostic, ...]:
        """Apply valid logical subtrees together, invalidating all cached authority once."""
        diagnostics = []
        changed = False
        for raw in paths:
            path = PurePosixPath(raw.replace("\\", "/"))
            try:
                if (
                    not raw.strip()
                    or path == PurePosixPath(".")
                    or path.is_absolute()
                    or PureWindowsPath(raw).drive
                    or ".." in path.parts
                    or not (self.root / path).resolve().is_relative_to(self.root)
                ):
                    raise ValueError("Policy exclusion must name an in-root logical subtree")
            except (ValueError, OSError, RuntimeError) as exc:
                diagnostics.append(
                    SourceDiagnostic(raw, "scope", "invalid_submodule_path", str(exc))
                )
                continue
            key = path.as_posix()
            if self._logical_exclusions.get(key) != (reason, origin):
                self._logical_exclusions[key] = reason, origin
                changed = True
        if changed:
            self._cache.clear()
            self.matcher.clear_views()
        return tuple(diagnostics)

    def _compile(self, lines: Sequence[str], origin: str) -> list[_Rule]:
        return [_Rule(self.root, line, origin, GitWildMatchPattern(line)) for line in lines]

    def add_ignore(
        self,
        base: str,
        lines: Sequence[str],
        *,
        origin: str,
        priority: int = 20,
        repository: Path | None = None,
    ) -> None:
        """Compile once per source and discard decisions affected by new rules."""
        source = RuleSource(origin, base, tuple(lines))
        if source in self.sources:
            return
        self.sources.append(source)
        absolute_base = (self.root / base).resolve()
        owner = repository or next(
            (p for p in (absolute_base, *absolute_base.parents) if p in self._repositories),
            self.root,
        )
        for index, line in enumerate(lines):
            compiled = GitRule(len(self.rules), owner, absolute_base, line, origin, priority, index)
            if compiled.pattern.include is not None:
                self.rules.append(_Rule(absolute_base, line, origin, compiled.pattern, priority))
                self.matcher.add(compiled)
        # Rule precedence is independent of initialization/traversal order.
        self._cache.clear()

    def register_repository(self, worktree: Path) -> None:
        """Register only contexts verified by the caller before adding their rules."""
        if worktree not in self._repositories:
            self._repositories.add(worktree)
            self.matcher.clear_views()
            self._cache.clear()

    def add_rule_source(
        self, source: RuleSource, *, base: str, origin: str, repository: Path | None = None
    ) -> None:
        """Keep Git global/info exclusions below project and nested ignore files."""
        priority = {"git-global-exclude": 0, "git-info-exclude": 10}.get(source.path, 20)
        self.add_ignore(base, source.lines, origin=origin, priority=priority, repository=repository)

    def decide_project(self, path: str, *, is_dir: bool) -> SourceDecision:
        return self._decide(path, is_dir, "")

    def decide(self, path: str, *, is_dir: bool, language: str) -> SourceDecision:
        return self._decide(path, is_dir, language)

    def should_descend(self, path: str) -> bool:
        return self.traversal_decision(path).traverse

    def traversal_decision(self, path: str) -> SourceDecision:
        """Use one decision for pruning, reporting and permission to load local rules."""
        project = self.decide_project(path, is_dir=True)
        if not project.traverse:
            return project
        rejected = []
        for name in self.specs:
            decision = self.decide(path, is_dir=True, language=name)
            if decision.traverse:
                return project
            rejected.append((name, decision))
        return SourceDecision(
            False,
            False,
            "language_filter",
            ",".join(name for name, _ in rejected),
            "; ".join(f"{name}:{decision.pattern}" for name, decision in rejected),
        )

    def _decide(self, path: str, is_dir: bool, language: str) -> SourceDecision:
        return self._state(path, is_dir, language).decision

    def _state(self, path: str, is_dir: bool, language: str) -> DirectoryState:
        """Cache both the decision and the authority needed by its children."""
        key = (path, is_dir, language)
        if key not in self._cache:
            self._cache[key] = self._evaluate(path, is_dir, language)
        return self._cache[key]

    def _corridor_rule(self, key: str) -> _Rule:
        return (self.includes if key[0] == "i" else self.rules)[int(key[1:])]

    def _evaluate(self, path: str, is_dir: bool, language: str) -> DirectoryState:
        """Apply boundaries, inherited authority, native rules and explicit selection."""
        relative = PurePosixPath(path)
        absolute = self.root / relative
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or any(part in (".git", ".codesense") for part in relative.parts)
        ):
            return DirectoryState(SourceDecision(False, False, "hard_boundary"))
        resolved = absolute.resolve()
        if not resolved.is_relative_to(self.root) or any(
            resolved.is_relative_to(output) for output in self.excluded
        ):
            return DirectoryState(SourceDecision(False, False, "hard_boundary"))
        if any(part in (".git", ".codesense") for part in resolved.relative_to(self.root).parts):
            return DirectoryState(SourceDecision(False, False, "hard_boundary"))
        for prefix in (relative, *relative.parents):
            exclusion = self._logical_exclusions.get(prefix.as_posix())
            if exclusion:
                reason, origin = exclusion
                return DirectoryState(
                    SourceDecision(False, False, reason, origin, prefix.as_posix())
                )
        for rule in self.excludes:
            if rule.matches(absolute, is_dir):
                return DirectoryState(
                    SourceDecision(False, False, "explicit_exclude", rule.origin, rule.text)
                )
        parent_path = relative.parent.as_posix()
        parent_state = DirectoryState(SourceDecision(True, True))
        if parent_path != ".":
            parent_state = self._state(parent_path, True, language)
        parent = parent_state.decision
        if not parent.traverse:
            return parent_state
        if not parent.included and not any(
            rule.matches(absolute, is_dir) or (is_dir and rule.corridor(absolute))
            for rule in map(self._corridor_rule, parent_state.corridor_targets)
        ):
            return DirectoryState(SourceDecision(False, False, parent.reason))
        spec = self.specs.get(language)
        default_block = not parent.included
        if is_dir:
            default_block |= relative.name in PROJECT_DEFAULT_IGNORED_DIRS
            default_block |= bool(spec and relative.name in spec.rules.directories)
        elif spec:
            default_block |= any(fnmatch.fnmatchcase(relative.name, p) for p in spec.rules.files)
        if spec:
            default_block |= any(relative.match(p) for p in spec.rules.paths)
        # Only authority for this branch can inherit a previously lifted Git rule.
        includes = {rule.text: rule for rule in self.includes}
        reopened = {
            item
            for item in parent_state.reopened_rules
            if includes[item.include_target].matches(absolute, is_dir)
            or (is_dir and includes[item.include_target].corridor(absolute))
        }
        suppressed = frozenset(item.rule_id for item in reopened)
        evidence = self.matcher.check(path, is_dir=is_dir, suppressed=suppressed)
        original_block = bool(evidence and evidence.ignored)
        # A directory include lifts actual blocking rules, not every matching rule.
        direct_includes = [
            rule
            for rule in self.includes
            if rule.matches(absolute, is_dir) and not rule.matches(absolute.parent, True)
        ]
        authorizers = [rule for rule in self.includes if rule.corridor(absolute)] if is_dir else []
        if is_dir:
            authorizers += direct_includes
            while evidence and evidence.ignored and authorizers:
                reopened.update(ReopenedRule(evidence.rule_id, r.text) for r in authorizers)
                suppressed = frozenset(item.rule_id for item in reopened)
                evidence = self.matcher.check(path, is_dir=True, suppressed=suppressed)
        last = self.rules[evidence.rule_id] if evidence else None
        explicit_block = bool(evidence and evidence.ignored)
        if (
            last
            and not last.pattern.include
            and not last.matches(absolute.parent, True)
            and (parent.included or last.corridor(absolute.parent))
        ):
            default_block = False
        if direct_includes:
            default_block = False
            explicit_block = False
        elif original_block and authorizers:
            # A lifted ancestor is a passage, not an invitation to its siblings.
            default_block = True
        included = not (default_block or explicit_block)
        if (
            included
            and not is_dir
            and spec
            and spec.legacy_accepts
            and not spec.legacy_accepts(path)
        ):
            return DirectoryState(SourceDecision(False, False, "legacy_path_filter"))
        corridors = []
        if is_dir and not included:
            corridors.extend(f"i{i}" for i, r in enumerate(self.includes) if r.corridor(absolute))
            if not explicit_block and not original_block:
                corridors.extend(
                    f"g{i}"
                    for i, r in enumerate(self.rules)
                    if not r.pattern.include and r.corridor(absolute)
                )
        reason = (
            "selected" if included else ("gitignore" if explicit_block else "default_blacklist")
        )
        return DirectoryState(
            SourceDecision(
                included,
                bool(is_dir and (included or corridors)),
                reason,
                last.origin if last else "defaults",
                last.text if last else relative.name,
            ),
            tuple(corridors),
            tuple(sorted(reopened, key=lambda item: (item.rule_id, item.include_target))),
        )
