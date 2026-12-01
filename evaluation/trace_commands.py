"""Recognize static source commands in recorded shell calls."""

from __future__ import annotations

import posixpath
import re
import shlex
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal

_SHELL_PART = re.compile(r"""'[^']*'|"(?:\\.|[^"\\])*"|\\.|&&|<<|.""")
_OPERATORS = frozenset(";&|<>()")
_SEARCH_PROGRAMS = {"find", "grep", "ls", "rg"}
_FIND_ARGUMENTS = {"-name", "-iname", "-path", "-ipath", "-type", "-maxdepth", "-mindepth"}
_SEARCH_VALUE_FLAGS = {"-A", "-B", "-C", "-g", "--glob", "-t", "--type", "-T", "--type-not"}
_SEARCH_LONG_FLAGS = {
    "--color",
    "--context",
    "--after-context",
    "--before-context",
    "--glob",
    "--type",
    "--type-not",
    "--max-count",
    "--exclude",
    "--include",
    "--exclude-dir",
}
_SEARCH_TOGGLES = {
    "--line-number",
    "--no-line-number",
    "--with-filename",
    "--no-filename",
    "--ignore-case",
    "--fixed-strings",
    "--word-regexp",
    "--hidden",
    "--no-ignore",
    "--files-with-matches",
    "--no-heading",
    "--heading",
    "--recursive",
    "--extended-regexp",
    "--perl-regexp",
    "--smart-case",
    "--column",
    "--",
    "--no-messages",
}


@dataclass(frozen=True, slots=True)
class SourceAction:
    kind: Literal["search", "enumerate", "read_range", "read_file"]
    paths: tuple[str, ...] = ()
    lines: tuple[int, int] | None = None
    cwd: str = "."
    numbered: bool = False


def repository_path(path: str, *, workspace_root: str, cwd: str) -> str | None:
    """Resolve a static path inside the trace workspace using POSIX semantics."""
    if not path or path.startswith(("~", "//")):
        return None
    root = posixpath.normpath(workspace_root)
    if not root.startswith("/"):
        return None
    location = posixpath.normpath(posixpath.join(root, cwd, path))
    if not PurePosixPath(location).is_relative_to(root):
        return None
    return str(PurePosixPath(location).relative_to(root))


def split_and_commands(command: str) -> tuple[str, ...]:
    """Split simple shell chains at actual && tokens."""
    if "&&" not in command:
        return ()
    parts = []
    start = 0
    end = len(command)
    for match in _SHELL_PART.finditer(command):
        token = match[0]
        position = match.start()
        if token == "#" and (position == 0 or command[position - 1].isspace()):
            end = position
            break
        if token in {"<<", "'"} or token == '"':
            return ()  # A heredoc or malformed quote can hide command-looking text.
        if token == "`" or command.startswith("$(", position):
            return ()  # Command substitutions are outside simple && chains.
        if token == "&&":
            parts.append(command[start:position])
            start = match.end()
    if not parts:
        return ()
    parts.append(command[start:end])
    return tuple(part.strip() for part in parts)


def is_search_command_head(command: str) -> bool:
    """Check a shell command head against the search and enumeration whitelist."""
    try:
        tokens = shlex.split(command, comments=True)
    except ValueError:
        return False
    if not tokens:
        return False
    program = tokens[0]
    if program == "find" and any(
        operator in tokens for operator in ("-exec", "-execdir", "-delete", "-ok", "-okdir")
    ):
        return False
    return program in _SEARCH_PROGRAMS or tokens[:2] == ["git", "grep"]


def is_compound_search(command: str) -> bool:
    """Recognize whitelisted command heads in an unquoted && chain."""
    return any(is_search_command_head(part) for part in split_and_commands(command))


def search_command_prefix(command: str) -> str:
    """Keep the arguments before a pipe or redirection for path verification."""
    for match in _SHELL_PART.finditer(command):
        if match[0] not in {"|", "<", ">"}:
            continue
        end = match.start()
        if match[0] != "|" and re.search(r"(?:^|\s)[012]$", command[:end]):
            end -= 1
        return command[:end].rstrip()
    return command


def parse_source_actions(
    command: str, *, workspace_root: str, cwd: str
) -> tuple[SourceAction, ...]:
    """Parse one whitelisted command, optionally with a static cd and simple pipe."""
    if not _is_static_shell(command):
        return ()
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>()")
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return ()
    if len(tokens) >= 4 and tokens[0] == "cd" and tokens[2] == "&&":
        if tokens[1].startswith(("-", "~")) or any(char in tokens[1] for char in "*?{}[]"):
            return ()
        cwd = posixpath.join(workspace_root, cwd, tokens[1])
        tokens = tokens[3:]
    directory = repository_path(".", workspace_root=workspace_root, cwd=cwd)
    if not tokens or directory is None:
        return ()
    resolved_cwd = posixpath.normpath(posixpath.join(workspace_root, directory))
    if tokens.count("|") > 1:
        return ()
    pipe = tokens.index("|") if "|" in tokens else len(tokens)
    args, tail = tokens[:pipe], tokens[pipe + 1 :]
    if not args or (pipe < len(tokens) and not tail):
        return ()
    if any(token and all(char in _OPERATORS for char in token) for token in (*args, *tail)):
        return ()
    action = _command_action(args, tail)
    if action is None:
        return ()
    kind, paths, lines = action
    resolved_paths = []
    for path in paths:
        if any(char in path for char in "*?{}[]") or path.startswith("-"):
            return ()
        resolved = repository_path(path, workspace_root=workspace_root, cwd=resolved_cwd)
        if resolved is None:
            return ()
        resolved_paths.append(resolved)
    return (SourceAction(kind, tuple(resolved_paths), lines, directory, args[0] == "nl"),)


def is_shell_edit(command: str) -> bool:
    """Identify shell edits without treating quoted search patterns as operators."""
    shell = _SHELL_PART.sub(
        lambda match: " " * len(match[0]) if match[0].startswith(("'", '"', "\\")) else match[0],
        command,
    )
    writes = re.finditer(r"(?<![<>=])>{1,2}(?![=>])", shell)
    if any(
        not re.match(r"\s*(?:/dev/null(?:\s|$)|&[12](?:\s|$))", command[match.end() :])
        for match in writes
    ):
        return True
    starts = r"(?:^|&&|\|\||[;|\n])\s*"
    if re.search(
        starts + r"(?:apply_patch|tee|mv|cp|rm|truncate|sed\s+-\w*i\w*|git\s+(?:apply|restore))\b",
        shell,
    ):
        return True
    return bool(
        re.search(starts + r"python(?:3(?:\.\d+)?)?\s", shell)
        and re.search(r"\b(?:write_text|write_bytes|write|writelines|unlink)\s*\(", command)
    )


def _is_static_shell(command: str) -> bool:
    """Reject interpolation and redirection while allowing quoted regex literals."""
    if "\r" in command or "\n" in command:
        return False
    for part in _SHELL_PART.findall(command):
        if part.startswith("'"):
            continue
        if len(part) > 1 and part.startswith('"'):
            if any(char in re.sub(r"\\.", "", part[1:-1]) for char in "$`"):
                return False
        elif part in {"$", "`", "<", "<<", ">", "#"}:
            return False
    return True


_ActionSpec = tuple[
    Literal["search", "enumerate", "read_range", "read_file"],
    tuple[str, ...],
    tuple[int, int] | None,
]


def _command_action(args: list[str], tail: list[str]) -> _ActionSpec | None:
    program, *args = args
    if program == "nl" and len(args) == 2 and args[0] == "-ba" and len(tail) == 3:
        return _sed_action([*tail[1:], args[1]]) if tail[0] == "sed" else None
    if tail and not (len(tail) == 3 and tail[:2] == ["head", "-n"] and _positive(tail[2])):
        return None
    if program == "git" and args[:1] == ["grep"]:
        program, args = "grep", args[1:]
    if program in {"rg", "grep"} and "--files" not in args:
        paths = _search_paths(args)
        return ("search", paths, None) if paths is not None else None
    if tail:
        return None
    if program == "sed":
        return _sed_action(args)
    if program == "head" and len(args) == 3 and args[0] == "-n" and _positive(args[1]):
        return "read_range", (args[2],), (1, int(args[1]))
    if program == "cat" and len(args) == 1:
        return "read_file", tuple(args), None
    if program == "find":
        paths = _find_paths(args)
        return ("enumerate", paths, None) if paths is not None else None
    if program == "rg" and "--files" in args:
        paths = _search_paths([arg for arg in args if arg != "--files"], enumerate_files=True)
        return ("enumerate", paths, None) if paths is not None else None
    if program == "ls":
        return (
            "enumerate",
            tuple(arg for arg in args if arg != "--" and not re.fullmatch(r"-[aAl1]+", arg)),
            None,
        )
    return None


def _positive(value: str) -> bool:
    return bool(re.fullmatch(r"[1-9][0-9]{0,9}", value))


def _sed_action(args: list[str]) -> _ActionSpec | None:
    if len(args) != 3 or args[0] != "-n":
        return None
    match = re.fullmatch(r"([1-9][0-9]{0,9})(?:,([1-9][0-9]{0,9}))?p", args[1])
    if match is None:
        return None
    start, end = int(match[1]), int(match[2] or match[1])
    return ("read_range", (args[2],), (start, end)) if start <= end else None


def _find_paths(args: list[str]) -> tuple[str, ...] | None:
    """Allow directory operands followed by read-only predicates."""
    first_flag = next((i for i, arg in enumerate(args) if arg.startswith("-")), len(args))
    position = first_flag
    while position < len(args):
        option = args[position]
        if option == "-print":
            position += 1
        elif option in _FIND_ARGUMENTS and position + 1 < len(args):
            position += 2
        else:
            return None
    return tuple(args[:first_flag])


def _search_paths(args: list[str], *, enumerate_files: bool = False) -> tuple[str, ...] | None:
    """Identify explicit operands without mistaking a search pattern for a file."""
    operands = []
    explicit_pattern = literal = False
    position = 0
    while position < len(args):
        token = args[position]
        position += 1
        if literal or not token.startswith("-") or token == "-":
            operands.append(token)
        elif token == "--":
            literal = True
        elif token in {"-e", "--regexp"}:
            if position == len(args):
                return None
            explicit_pattern = True
            position += 1
        elif token in _SEARCH_VALUE_FLAGS or token in _SEARCH_LONG_FLAGS or token == "-m":
            if position == len(args):
                return None
            position += 1
        elif (
            token in _SEARCH_TOGGLES
            or ("=" in token and token.split("=", 1)[0] in _SEARCH_LONG_FLAGS)
            or re.fullmatch(r"-[nriHRsilFwPEhqNSuU]+|-[ABCm]\d+", token)
        ):
            continue
        else:
            return None
    if enumerate_files:
        return None if explicit_pattern else tuple(operands)
    if not (explicit_pattern or operands):
        return None
    return tuple(operands if explicit_pattern else operands[1:])
