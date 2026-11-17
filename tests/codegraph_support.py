"""Local CLI double exercising real argv, pipes and process cleanup."""

import sys
from pathlib import Path

_FAKE = r"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path
args = sys.argv[1:]
if os.environ.get("CG_CALLS"):
    with open(os.environ["CG_CALLS"], "a") as stream:
        stream.write(json.dumps(args) + "\n")
if args == ["--version"]:
    print("1.2.3")
    sys.exit(0)
root = Path(args[args.index("--path") + 1] if "--path" in args else args[1])
if args[0] in ("init", "index"):
    (root / ".codegraph").mkdir(exist_ok=True)
    (root / ".codegraph/codegraph.db").write_text("fake index")
    print("indexed")
elif args[0] == "status":
    print(json.dumps({"initialized": (root / ".codegraph/codegraph.db").exists(),
                      "version": "1.2.3", "projectPath": str(root),
                      "indexPath": str(root / ".codegraph")}))
elif args[0] == "query":
    query = args[-1]
    if query == "wait":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        if os.environ.get("CG_CHILD_PID"):
            Path(os.environ["CG_CHILD_PID"]).write_text(str(child.pid))
        print("partial", flush=True)
        time.sleep(60)
    if query == "error":
        print("[]")
        print("failed", file=sys.stderr)
        sys.exit(2)
    if query == "badjson":
        print("log before JSON\n[]")
    elif query == "empty":
        print("[]")
    elif os.environ.get("CG_JSON"):
        print(os.environ["CG_JSON"])
    else:
        print(json.dumps([{"node": {"id": "n1", "name": "run", "kind": "method",
              "filePath": "src/A.java", "startLine": 1}, "score": 3.5}]))
        print("Results truncated at 1", file=sys.stderr)
"""


def make_cli(directory: Path) -> Path:
    """Create an executable using the same interpreter as the test suite."""
    path = directory / "fake-codegraph"
    path.write_text(f"#!{sys.executable}\n" + _FAKE)
    path.chmod(0o755)
    return path


def make_source(root: Path) -> Path:
    """Create an existing source file that native hits can point to."""
    path = root / "src/A.java"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("class A { void run() {} }\n")
    return root


def make_git_checkout(data_root: Path) -> tuple[str, Path]:
    """Create a committed local target in the same layout as the checkout cache."""
    import subprocess

    root = make_source(data_root / "projects" / "seed")
    commands = [
        ["init", "-q"],
        ["add", "src/A.java"],
        [
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
    ]
    for args in commands:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    commit = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    target = root.parent / f"example__demo__{commit}"
    root.rename(target)
    return commit, target
