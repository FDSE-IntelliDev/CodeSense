"""Start the unified evaluation viewer; implementation lives in viewer/."""

import sys
from pathlib import Path

if __package__:
    from .viewer.app import serve
else:
    # Include the repository for the shared offline scoring modules as well as
    # the viewer package when launched directly from an arbitrary directory.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from evaluation.viewer.app import serve

PORT = 8767
ROOTS = {
    "Claude": Path(__file__).resolve().parent / "claude" / "outputs",
    "CodeGraph": Path(__file__).resolve().parent / "codegraph" / "outputs",
    "CodeSense": Path(__file__).resolve().parents[1] / "outputs",
}


def main() -> int:
    """Inject manually editable startup parameters into the viewer package."""
    return serve(roots=ROOTS, port=PORT)


if __name__ == "__main__":
    raise SystemExit(main())
