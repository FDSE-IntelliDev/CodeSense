"""Export IDE-debuggable codegen artifacts or replay a saved report offline."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

DEFAULT_EVAL_JSON = ""
DEFAULT_QUERY_ID = ""
DEFAULT_OUT_DIR = ""


def main(argv: list[str] | None = None) -> int:
    """Parse injectable parameters; all replay behavior lives in evaluation/."""
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    from evaluation.script_replay import (
        export_debug_scripts,
        replay_evaluation,
        replay_output_directory,
    )

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--eval-json", type=Path, default=DEFAULT_EVAL_JSON or None)
    parser.add_argument("--query-id", default=DEFAULT_QUERY_ID)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR or None)
    parser.add_argument("--indexes-dir", type=Path, default=root / "evaluation/projects/.indexes")
    parser.add_argument("--batch", action="store_true")
    args = parser.parse_args(argv)
    if not args.eval_json or (not args.batch and not args.query_id):
        parser.error("--eval-json and (unless --batch) --query-id are required")
    if args.batch:
        report = replay_evaluation(args.eval_json, indexes_dir=args.indexes_dir)
        output = (args.out_dir or root / "outputs/replay") / "replay-evaluation.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(output.resolve())
    else:
        out = args.out_dir or root / replay_output_directory(args.eval_json, args.query_id)
        paths = export_debug_scripts(
            args.eval_json, args.query_id, out_dir=out, indexes_dir=args.indexes_dir
        )
        for path in paths.values():
            print(path.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
