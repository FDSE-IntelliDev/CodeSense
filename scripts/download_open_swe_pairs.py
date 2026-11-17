"""Download paired successful/failed Java rollouts from Open-SWE-Traces v1.0.

Requires ``pip install -e '.[evaluation]'``. Run from the repository root:
``python scripts/download_open_swe_pairs.py --max-pairs 10``.
Omit ``--max-pairs`` to download every matching task.
"""

import argparse
import logging
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from evaluation.trace_adapters.open_swe_pairs import download_from_hub  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, default=Path("outputs/open_swe_traces/open_swe_java_paired.jsonl")
    )
    parser.add_argument("--revision", default="main", help="Hub revision; resolved to a fixed SHA")
    parser.add_argument("--max-pairs", type=int, help="Limit task pairs for a small trial run")
    parser.add_argument("--overwrite", action="store_true", help="Replace an existing output")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    logging.getLogger("evaluation.trace_adapters.open_swe_pairs").setLevel(logging.INFO)
    stats = download_from_hub(
        args.output, revision=args.revision, max_pairs=args.max_pairs, overwrite=args.overwrite
    )
    print(f"Downloaded {stats['pairs']} task pairs, {stats['trajectories']} trajectories")
    print(f"Output: {args.output}")


if __name__ == "__main__":
    main()
