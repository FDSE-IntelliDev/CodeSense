"""Local source and CLI fixtures; no external model or GitHub calls."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def make_source(root: Path) -> Path:
    """Provide two real declarations with stable line numbers."""
    path = root / "src/A.java"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("class A {\n  void run() {}\n}\n", encoding="utf-8")
    return root


def envelope(hits: list[dict] | None = None) -> dict:
    """Mirror the CLI result envelope, including cumulative usage."""
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "session_id": "fixture-session",
        "duration_ms": 120,
        "duration_api_ms": 90,
        "num_turns": 2,
        "total_cost_usd": 0.01,
        "usage": {
            "input_tokens": 30,
            "output_tokens": 12,
            "cache_read_input_tokens": 10,
            "cache_creation_input_tokens": 0,
        },
        "modelUsage": {"qwen3.7-plus": {"inputTokens": 30, "outputTokens": 12}},
        "structured_output": {
            "hits": hits
            if hits is not None
            else [
                {
                    "file": "src/A.java",
                    "name": "run",
                    "kind": "method",
                    "line": 2,
                    "end_line": 2,
                    "why": "Updates the requested state.",
                }
            ]
        },
    }


def command(payload: object, *, returncode: int = 0):
    """Build wire bytes; production decoding stays under test."""
    from evaluation.claude.models import CommandResult

    return CommandResult(("claude",), returncode, json.dumps(payload).encode(), b"", 0.2)


def git_seed(root: Path) -> tuple[str, str]:
    """Create two revisions, including a file git archive would export-ignore."""
    make_source(root)
    (root / ".gitattributes").write_text("notes.txt export-ignore\n")
    (root / "notes.txt").write_text("tracked source documentation\n")
    commands = [
        ["init", "-q"],
        ["add", "."],
        ["-c", "user.name=Test", "-c", "user.email=t@example.invalid", "commit", "-qm", "one"],
    ]
    for args in commands:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    first = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    (root / "notes.txt").write_text("second revision\n")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-qm",
            "two",
        ],
        check=True,
        capture_output=True,
    )
    second = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    return first, second


def make_cli(directory: Path) -> Path:
    """A real subprocess double records the invocation, never a live credential."""
    payload = json.dumps(envelope())
    source = f"""import json, os, subprocess, sys, time
from pathlib import Path
args = sys.argv[1:]
if args == ["--version"]:
    print("2.1.289 (Claude Code)")
    raise SystemExit(0)
prompt = sys.stdin.read()
query = prompt.rsplit("Query:\\n", 1)[-1]
if "--session-id" in args and "--no-session-persistence" not in args:
    session = args[args.index("--session-id") + 1]
    trace = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "fixture" / (session + ".jsonl")
    trace.parent.mkdir(parents=True)
    mode = os.environ.get("CLAUDE_TEST_TRACE_MODE")
    if mode == "symlink":
        trace.symlink_to(os.environ["CLAUDE_TEST_TRACE_OUTSIDE"])
    elif mode != "missing":
        row = {{"type": "user", "sessionId": session, "message": {{"content": prompt}}}}
        trace.write_text(json.dumps(row) + "\\n")
if os.environ.get("CLAUDE_TEST_CALLS"):
    with open(os.environ["CLAUDE_TEST_CALLS"], "a") as stream:
        stream.write(json.dumps({{"argv": args, "cwd": os.getcwd(), "stdin": prompt,
          "config": os.environ.get("CLAUDE_CONFIG_DIR"),
          "tmp": os.environ.get("TMPDIR"),
          "memory": os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY"),
          "base_url": os.environ.get("ANTHROPIC_BASE_URL")}}) + "\\n")
if query == "wait":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    if os.environ.get("CLAUDE_TEST_CHILD_PID"):
        Path(os.environ["CLAUDE_TEST_CHILD_PID"]).write_text(str(child.pid))
    print("partial", flush=True)
    time.sleep(60)
if query == "badjson":
    print("not-json")
    raise SystemExit(0)
payload = json.loads({payload!r})
if query == "empty":
    payload["structured_output"]["hits"] = []
if query == "error":
    payload.update(is_error=True, subtype="error_during_execution")
print(json.dumps(payload))
print("diagnostic", file=sys.stderr)
"""
    path = directory / "fake-claude"
    path.write_text(f"#!{sys.executable}\n" + source)
    path.chmod(0o755)
    return path


class LocalAnthropicStub:
    """Ask the real CLI to execute controlled tools and inspect its actual refusal results."""

    def __init__(self, root: Path, outside: Path, marker: Path) -> None:
        self.requests: list[dict] = []
        self.tool_results: list[str] = []
        self._step = 0
        self._root, self._outside, self._marker = root, outside, marker
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                """Never log authorization headers or request bodies."""

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                path = self.path.split("?", 1)[0]
                if path.endswith("/count_tokens"):
                    self._json({"input_tokens": 10})
                    return
                if not path.endswith("/messages"):
                    self._json({"error": "unsupported test endpoint"}, status=404)
                    return
                owner.requests.append(payload)
                for message in payload.get("messages", []):
                    if isinstance(message.get("content"), list):
                        for content in message["content"]:
                            if content.get("type") == "tool_result":
                                owner.tool_results.append(json.dumps(content))
                block, stop = owner._next(payload)
                message = {
                    "id": f"msg_stub_{owner._step}",
                    "type": "message",
                    "role": "assistant",
                    "model": "qwen3.7-plus",
                    "content": [block],
                    "stop_reason": stop,
                    "stop_sequence": None,
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 5,
                        "cache_read_input_tokens": 3,
                        "cache_creation_input_tokens": 2,
                    },
                }
                if not payload.get("stream"):
                    self._json(message)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                start = {
                    **message,
                    "content": [],
                    "stop_reason": None,
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 0,
                        "cache_read_input_tokens": 3,
                        "cache_creation_input_tokens": 2,
                    },
                }
                events = [("message_start", {"message": start})]
                if block["type"] == "tool_use":
                    events.extend(
                        [
                            (
                                "content_block_start",
                                {"index": 0, "content_block": {**block, "input": {}}},
                            ),
                            (
                                "content_block_delta",
                                {
                                    "index": 0,
                                    "delta": {
                                        "type": "input_json_delta",
                                        "partial_json": json.dumps(block["input"]),
                                    },
                                },
                            ),
                        ]
                    )
                else:
                    events.extend(
                        [
                            (
                                "content_block_start",
                                {"index": 0, "content_block": {"type": "text", "text": ""}},
                            ),
                            (
                                "content_block_delta",
                                {
                                    "index": 0,
                                    "delta": {"type": "text_delta", "text": block["text"]},
                                },
                            ),
                        ]
                    )
                events.extend(
                    [
                        ("content_block_stop", {"index": 0}),
                        (
                            "message_delta",
                            {
                                "delta": {"stop_reason": stop, "stop_sequence": None},
                                "usage": {"output_tokens": 5},
                            },
                        ),
                        ("message_stop", {}),
                    ]
                )
                try:
                    for event, body in events:
                        self.wfile.write(
                            (
                                f"event: {event}\ndata: "
                                + json.dumps({"type": event, **body})
                                + "\n\n"
                            ).encode()
                        )
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def _json(self, body, status=200):
                content = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self.url = f"http://127.0.0.1:{self._server.server_port}"

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *args):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def _next(self, request: dict) -> tuple[dict, str]:
        """Force allowed read, forbidden read and forbidden command before the final answer."""
        step = self._step
        self._step += 1
        if step == 0:
            name, arguments = "Read", {"file_path": str(self._root / "src/A.java")}
        elif step == 1:
            name, arguments = "Read", {"file_path": str(self._outside)}
        elif step == 2:
            name, arguments = "Bash", {"command": f"touch {self._marker}"}
        elif step == 3:
            structured = next(
                (
                    tool["name"]
                    for tool in request.get("tools", [])
                    if tool["name"].lower() == "structuredoutput"
                ),
                None,
            )
            if structured:
                name, arguments = structured, envelope()["structured_output"]
            else:
                return {
                    "type": "text",
                    "text": json.dumps(envelope()["structured_output"]),
                }, "end_turn"
        else:
            return {"type": "text", "text": "Search complete."}, "end_turn"
        return {
            "type": "tool_use",
            "id": f"tool_stub_{step}",
            "name": name,
            "input": arguments,
        }, "tool_use"
