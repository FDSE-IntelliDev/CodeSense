"""Start the unified evaluation viewer; implementation lives in viewer/."""

from pathlib import Path

if __package__:
    from .viewer.app import serve
else:
    # Direct execution places evaluation/ (not the repository) on sys.path.
    from viewer.app import serve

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
