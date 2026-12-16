"""Parse a fixed acceptance plan. Every feature names a text operation."""
import json
import re
from dataclasses import dataclass
from graphlib import TopologicalSorter, CycleError
from pathlib import Path


@dataclass(frozen=True)
class Feature:
    id: str
    priority: int
    dependencies: tuple[str, ...]
    cases: tuple[tuple[str, str], ...]


def read_plan(path):
    items = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(items, list) or not items:
        raise ValueError("expected a nonempty feature list")
    plan = {}
    for row in items:
        if not isinstance(row, dict) or set(row) != {"id", "priority", "dependencies", "cases"}:
            raise ValueError("invalid feature shape")
        name, rank, deps, cases = (row[k] for k in ("id", "priority", "dependencies", "cases"))
        if not isinstance(name, str) or not re.fullmatch("[a-z][a-z0-9_]*", name) or name in plan:
            raise ValueError("invalid or duplicate ID")
        if type(rank) is not int or not 1 <= rank <= 100:
            raise ValueError("priority must be 1..100")
        if (not isinstance(deps, list) or not all(isinstance(d, str) for d in deps)
                or len(set(deps)) != len(deps)):
            raise ValueError("invalid dependencies")
        if not isinstance(cases, list) or not cases or not all(
            isinstance(c, list) and len(c) == 2 and all(isinstance(s, str) for s in c)
            for c in cases
        ):
            raise ValueError("each feature needs input and expected text pairs")
        plan[name] = Feature(name, rank, tuple(deps), tuple(map(tuple, cases)))
    if any(d not in plan for f in plan.values() for d in f.dependencies):
        raise ValueError("unknown dependency")
    try:
        TopologicalSorter({k: f.dependencies for k, f in plan.items()}).prepare()
    except CycleError as exc:
        raise ValueError("dependency cycle") from exc
    return plan
