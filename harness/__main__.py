import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from .session import step

PLAN = Path(__file__).with_name("plan.json")


def main():
    parser = argparse.ArgumentParser(description="Resume a text-service delivery session")
    parser.add_argument("--state", type=Path, help="advance one step in a persistent database")
    args = parser.parse_args()
    if args.state:
        print(json.dumps(step(args.state, PLAN)))
        return
    with TemporaryDirectory(dir=".") as scratch:
        db = Path(scratch) / "demo.db"
        print(json.dumps(step(db, PLAN)))
        # New behavior works, but this patch also breaks a previous feature.
        print(json.dumps(step(db, PLAN, lambda key: {key: ["collapse", "lower"], "clean": ["upper"]})))
        for _ in range(3):
            print(json.dumps(step(db, PLAN)))


if __name__ == "__main__":
    main()
