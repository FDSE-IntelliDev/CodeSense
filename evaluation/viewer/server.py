"""Read-only loopback HTTP portal for explicitly selected evaluation reports."""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .catalog import ReportCatalog
from .page import unified_page


class _Server(ThreadingHTTPServer):
    daemon_threads = True


class UnifiedEvaluationViewer:
    """Own an offline catalog/server, independently of the live SSE observer."""

    def __init__(self, server: _Server, thread: threading.Thread) -> None:
        self._server = server
        self._thread = thread
        self._closed = False
        self.url = f"http://127.0.0.1:{server.server_port}/"

    @classmethod
    def start(cls, *, roots: Mapping[str, Path], port: int = 8767) -> UnifiedEvaluationViewer:
        """Inject discovery roots before listening; importing never reads disk."""
        catalog = ReportCatalog(roots)
        catalog.refresh()
        page = unified_page().encode("utf-8")

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                """Keep the terminal reserved for startup URL and actionable errors."""

            def send_body(self, status: int, data: bytes, content_type: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(data)

            def send_json(self, status: int, data: object) -> None:
                self.send_body(
                    status,
                    json.dumps(data, ensure_ascii=False).encode(),
                    "application/json; charset=utf-8",
                )

            def local_request(self) -> bool:
                # Prevent foreign pages or DNS rebinding from using the local
                # report reader. Direct localhost requests may omit Origin.
                host = self.headers.get("Host", "")
                hosts = {
                    f"127.0.0.1:{self.server.server_port}",
                    f"localhost:{self.server.server_port}",
                }
                origin = self.headers.get("Origin")
                if host not in hosts or (origin and origin not in {f"http://{h}" for h in hosts}):
                    self.send_json(403, {"error": "only same-origin localhost access is allowed"})
                    return False
                return True

            def do_GET(self):
                if not self.local_request():
                    return
                path = urlsplit(self.path).path
                if path == "/":
                    self.send_body(200, page, "text/html; charset=utf-8")
                elif path == "/api/reports":
                    self.send_json(200, catalog.refresh())
                else:
                    self.send_json(404, {"error": "not found"})

            def do_POST(self):
                if not self.local_request():
                    return
                if urlsplit(self.path).path != "/api/load":
                    self.send_json(404, {"error": "not found"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 65536:
                        raise ValueError("request must contain at most 64 KiB of JSON")
                    if self.headers.get_content_type() != "application/json":
                        raise ValueError("Content-Type must be application/json")
                    payload = json.loads(self.rfile.read(length))
                    if not isinstance(payload, dict) or set(payload) != {"ids", "mode"}:
                        raise ValueError("only ids and mode are accepted")
                    result = catalog.load(payload["ids"], payload["mode"])
                except (ValueError, UnicodeError) as exc:
                    self.send_json(400, {"error": str(exc)})
                    return
                self.send_json(200, result)

        server = _Server(("127.0.0.1", port), Handler)
        thread = threading.Thread(
            target=server.serve_forever, name="evaluation-viewer", daemon=True
        )
        try:
            thread.start()
        except Exception:
            server.server_close()
            raise
        return cls(server, thread)

    def close(self) -> None:
        """Idempotently stop the listener and release its bound port."""
        if not self._closed:
            self._closed = True
            self._server.shutdown()
            self._server.server_close()
            self._thread.join(timeout=5)
