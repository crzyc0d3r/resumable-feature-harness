"""Shared plan catalog, input validation and a seeded fallible proposer.

The helpers here never decide whether a change is accepted. Acceptance always
comes from ``harness.session.step`` and its evaluator. The in-memory baselines
reuse ``harness.session.evaluate`` so both sides grade with the same examples.
"""
from contextlib import closing
import copy
import json
import math
import random
import re
import sqlite3
from graphlib import CycleError, TopologicalSorter
from itertools import permutations
from pathlib import Path

from harness.session import OPERATIONS, transform
from harness.store import replay

ID_PATTERN = re.compile(r"[a-z][a-z0-9_]*")
FEATURE_KEYS = frozenset({"id", "priority", "dependencies", "recipe", "cases"})
MAX_FEATURES = 400
MAX_SESSIONS = 20000

#: Every operation sequence of length one or two without repeats (16 recipes).
RECIPE_SPACE = tuple(
    sorted({(op,) for op in OPERATIONS} | set(permutations(sorted(OPERATIONS), 2)))
)

#: Field normalizers for a customer-record import service.
DEFAULT_CATALOG = (
    {"id": "strip_padding", "priority": 90, "dependencies": [], "recipe": ["trim"],
     "cases": [["  alice@example.com ", "alice@example.com"], ["  Mary  Ann ", "Mary  Ann"]]},
    {"id": "email_key", "priority": 80, "dependencies": ["strip_padding"],
     "recipe": ["trim", "lower"],
     "cases": [["  Alice.Smith@Example.COM ", "alice.smith@example.com"],
               ["BOB@MAIL.org", "bob@mail.org"]]},
    {"id": "country_code", "priority": 60, "dependencies": ["strip_padding"],
     "recipe": ["trim", "upper"], "cases": [[" us", "US"], ["gb ", "GB"]]},
    {"id": "city_key", "priority": 60, "dependencies": ["strip_padding"],
     "recipe": ["collapse", "lower"],
     "cases": [["  New   York ", "new york"], ["SAN  Jose", "san jose"]]},
    {"id": "display_name", "priority": 50, "dependencies": [], "recipe": ["collapse"],
     "cases": [["Ada   Lovelace", "Ada Lovelace"], [" Grace  Hopper ", "Grace Hopper"]]},
    {"id": "sku_code", "priority": 40, "dependencies": ["country_code"],
     "recipe": ["collapse", "upper"], "cases": [[" ab  12 ", "AB 12"], ["x9   kit", "X9 KIT"]]},
)

_SYNTHETIC_RECIPES = (("trim",), ("trim", "lower"), ("trim", "upper"),
                      ("collapse",), ("collapse", "lower"), ("collapse", "upper"))
_SYNTHETIC_INPUTS = ("  Acme   Corp ", "berlin  Mitte", " ZIP 10115 ", "Order  #A12 ",
                     "  sales@Acme.io", "Rio  de Janeiro ", " tier-2 ", "Unit  7B  ",
                     "  O'Neil, Pat", "NORTH  wing ", " vat  DE123", "Main St.  ")


def default_catalog():
    """Return a fresh deep copy of the bundled six-feature catalog."""
    return copy.deepcopy(list(DEFAULT_CATALOG))


def check_int(name, value, low, high):
    if type(value) is not int:
        raise TypeError(f"{name} must be an int, not {type(value).__name__}")
    if not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return value


def check_rate(name, value, high=0.95):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real number")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    if not 0.0 <= value <= high:
        raise ValueError(f"{name} must be between 0 and {high}")
    return value


def _sequence(name, value):
    if isinstance(value, (str, bytes, dict)) or not isinstance(value, (list, tuple)):
        raise TypeError(f"{name} must be a list or tuple")
    return list(value)


def validate_catalog(features):
    """Validate a feature catalog and return a normalized deep copy.

    Each feature needs ``id``, ``priority``, ``dependencies``, a reference
    ``recipe`` that the proposer treats as the intended change, and black-box
    ``cases``. The reference recipe must satisfy its own cases, otherwise the
    plan could never be delivered.
    """
    rows = _sequence("features", features)
    if not rows:
        raise ValueError("features must not be empty")
    if len(rows) > MAX_FEATURES:
        raise ValueError(f"at most {MAX_FEATURES} features are supported")
    seen, catalog = set(), []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise TypeError(f"feature {index} must be a dict")
        if set(row) != FEATURE_KEYS:
            raise ValueError(f"feature {index} must have exactly the keys {sorted(FEATURE_KEYS)}")
        name = row["id"]
        if not isinstance(name, str) or not ID_PATTERN.fullmatch(name):
            raise ValueError(f"feature {index} has an invalid id {name!r}")
        if name in seen:
            raise ValueError(f"duplicate feature id {name!r}")
        seen.add(name)
        priority = row["priority"]
        if type(priority) is not int or not 1 <= priority <= 100:
            raise ValueError(f"feature {name!r} priority must be an int from 1 to 100")
        deps = _sequence(f"feature {name!r} dependencies", row["dependencies"])
        if not all(isinstance(d, str) for d in deps):
            raise TypeError(f"feature {name!r} dependencies must be strings")
        if len(set(deps)) != len(deps):
            raise ValueError(f"feature {name!r} lists a dependency twice")
        if name in deps:
            raise ValueError(f"feature {name!r} depends on itself")
        recipe = _sequence(f"feature {name!r} recipe", row["recipe"])
        if not recipe or not all(isinstance(op, str) and op in OPERATIONS for op in recipe):
            raise ValueError(f"feature {name!r} recipe must list known operations "
                             f"{sorted(OPERATIONS)}")
        cases = _sequence(f"feature {name!r} cases", row["cases"])
        if not cases:
            raise ValueError(f"feature {name!r} needs at least one case")
        pairs = []
        for case in cases:
            pair = _sequence(f"feature {name!r} case", case)
            if len(pair) != 2 or not all(isinstance(s, str) for s in pair):
                raise ValueError(f"feature {name!r} cases must be [input, expected] strings")
            pairs.append([pair[0], pair[1]])
        inputs = [p[0] for p in pairs]
        if len(set(inputs)) != len(inputs):
            raise ValueError(f"feature {name!r} repeats a case input")
        for case_index, (text, expected) in enumerate(pairs):
            if transform({name: recipe}, name, text) != expected:
                raise ValueError(f"reference recipe for {name!r} fails case {case_index}")
        catalog.append({"id": name, "priority": priority, "dependencies": list(deps),
                        "recipe": list(recipe), "cases": pairs})
    for row in catalog:
        for dep in row["dependencies"]:
            if dep not in seen:
                raise ValueError(f"feature {row['id']!r} depends on unknown {dep!r}")
    try:
        TopologicalSorter({r["id"]: r["dependencies"] for r in catalog}).prepare()
    except CycleError as exc:
        raise ValueError("feature dependencies contain a cycle") from exc
    return catalog


def write_manifest(catalog, path):
    """Write the acceptance plan that ``harness.manifest.read_plan`` consumes."""
    rows = [{k: row[k] for k in ("id", "priority", "dependencies", "cases")} for row in catalog]
    Path(path).write_text(json.dumps(rows, indent=1, sort_keys=True), encoding="utf-8")
    return Path(path)


def next_feature(plan, accepted):
    """Return the highest-priority ready feature, ties broken by ascending ID.

    Mirrors the selection rule of ``harness.session.step`` for the in-memory
    baselines. Tests cross-check both orders.
    """
    done = set(accepted)
    ready = [f for f in plan.values() if f.id not in done and set(f.dependencies) <= done]
    return min(ready, key=lambda f: (-f.priority, f.id)).id


def _has_events_table(db):
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'"
    ).fetchone()
    return row is not None


def read_events(db_path):
    if not Path(db_path).exists():
        return []
    with closing(sqlite3.connect(db_path)) as db:
        if not _has_events_table(db):
            return []
        return [tuple(row) for row in
                db.execute("SELECT kind, feature, payload FROM events ORDER BY id")]


def replay_database(db_path):
    """Rebuild accepted routes and order from the durable log with ``replay``."""
    if not Path(db_path).exists():
        return {}, []
    with closing(sqlite3.connect(db_path)) as db:
        if not _has_events_table(db):
            return {}, []
        routes, accepted = replay(db)
    return routes, accepted


class FallibleProposer:
    """A seeded stand-in for a code generator that sometimes gets things wrong.

    Attempt ``k`` at feature ``name`` draws from ``Random("seed|name|k")``, so
    two runs that ask for the same feature attempt receive the same proposal.
    A wrong proposal swaps the reference recipe for another valid recipe. A
    collateral proposal also rewrites one already accepted route, the way a
    shared-code refactor can silently break an earlier feature.
    """

    def __init__(self, reference, *, seed, wrong_rate, collateral_rate):
        self.reference = {k: tuple(v) for k, v in reference.items()}
        self.seed = seed
        self.wrong_rate = wrong_rate
        self.collateral_rate = collateral_rate
        self.attempts = {}
        self.stats = {"proposals": 0, "wrong_recipes": 0, "collateral_edits": 0}

    def _alternative(self, rng, name):
        options = [r for r in RECIPE_SPACE if r != self.reference[name]]
        return list(rng.choice(options))

    def propose(self, name, accepted):
        attempt = self.attempts.get(name, 0)
        self.attempts[name] = attempt + 1
        rng = random.Random(f"{self.seed}|{name}|{attempt}")
        wrong_draw, own_alt = rng.random(), self._alternative(rng, name)
        collateral_draw, victim_draw = rng.random(), rng.random()
        self.stats["proposals"] += 1
        if wrong_draw < self.wrong_rate:
            self.stats["wrong_recipes"] += 1
            patch = {name: own_alt}
        else:
            patch = {name: list(self.reference[name])}
        candidates = sorted(set(accepted))
        if candidates and collateral_draw < self.collateral_rate:
            victim = candidates[int(victim_draw * len(candidates))]
            patch[victim] = self._alternative(rng, victim)
            self.stats["collateral_edits"] += 1
        return patch


def synthetic_catalog(size, seed):
    """Build a deterministic acyclic catalog of ``size`` normalizer features."""
    check_int("size", size, 1, MAX_FEATURES)
    check_int("seed", seed, -(2 ** 63), 2 ** 63 - 1)
    rng = random.Random(f"catalog|{seed}|{size}")
    rows = []
    for i in range(size):
        name = f"rule_{i:03d}"
        recipe = list(rng.choice(_SYNTHETIC_RECIPES))
        deps = sorted(f"rule_{j:03d}" for j in rng.sample(range(i), min(i, rng.randint(0, 2))))
        inputs = rng.sample(_SYNTHETIC_INPUTS, 2)
        cases = [[text, transform({name: recipe}, name, text)] for text in inputs]
        rows.append({"id": name, "priority": rng.randint(1, 100), "dependencies": deps,
                     "recipe": recipe, "cases": cases})
    return validate_catalog(rows)
