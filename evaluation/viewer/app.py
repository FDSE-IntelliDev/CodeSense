"""Lifecycle of the offline portal; startup parameters come from its entry point."""

import threading
from collections.abc import Mapping
from pathlib import Path

from .server import UnifiedEvaluationViewer


def serve(*, roots: Mapping[str, Path], port: int) -> int:
    """Print a manual URL and serve until Ctrl+C, always closing the listener."""
    viewer = UnifiedEvaluationViewer.start(roots=roots, port=port)
    print(f"evaluation viewer: {viewer.url}", flush=True)
    print("press Ctrl+C to exit", flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        viewer.close()
    return 0
