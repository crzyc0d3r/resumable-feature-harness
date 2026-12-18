"""Run the practical use cases: ``python -m use_cases [--json] [--seed N]``."""
import argparse
import json
import sys

from . import run_all


def _summary(report):
    lines = []
    for entry in report["use_cases"]:
        lines.append(f"== {entry['title']} ({entry['slug']})")
        lines.append(f"   {entry['summary']}")
        for key, value in entry["metrics"].items():
            lines.append(f"   {key:<44} {value}")
        lines.append("")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m use_cases",
                                     description="Run the offline practical use cases.")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    parser.add_argument("--seed", type=int, default=None,
                        help="override every use case's default seed")
    args = parser.parse_args(argv)
    if args.seed is not None and not -(2 ** 63) <= args.seed <= 2 ** 63 - 1:
        parser.error("--seed must fit in a signed 64-bit integer")
    report = run_all(seed=args.seed)
    if args.json:
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=True) + "\n")
    else:
        text = _summary(report)
        sys.stdout.write(text.encode("ascii", "replace").decode("ascii") + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
