"""Generate a single candidate, then evaluate it against the fixed contract."""
from .manifest import read_plan
from .store import journal, replay, append

OPERATIONS = {"trim": str.strip, "upper": str.upper, "lower": str.lower,
              "collapse": lambda text: " ".join(text.split())}


def transform(routes, name, text):
    for op in routes[name]:
        text = OPERATIONS[op](text)
    return text


def evaluate(plan, routes, names):
    failures = []
    for name in names:
        for i, (text, expected) in enumerate(plan[name].cases):
            actual = transform(routes, name, text)
            if actual != expected:
                failures.append({"feature": name, "case": i, "actual": actual,
                                 "expected": expected})
    return failures


def propose(name):
    recipes = {"label": ["trim", "upper"], "slug": ["collapse", "lower"],
               "clean": ["trim"]}
    return {name: recipes[name]}


def step(database, manifest, generator=propose, *, after_proposal=None):
    plan = read_plan(manifest)
    with journal(database, plan) as db:
        routes, accepted = replay(db)
        if evaluate(plan, routes, accepted):
            raise RuntimeError("baseline no longer passes")
        if len(accepted) == len(plan):
            return {"status": "complete", "accepted": accepted}
        ready = [f for f in plan.values() if f.id not in accepted
                 and set(f.dependencies).issubset(accepted)]
        name = min(ready, key=lambda f: (-f.priority, f.id)).id
        patch = generator(name)
        if not isinstance(patch, dict) or name not in patch or not set(patch) <= {*accepted, name}:
            raise ValueError("unexpected change target")
        for ops in patch.values():
            if not isinstance(ops, list) or not ops or any(
                not isinstance(op, str) or op not in OPERATIONS for op in ops
            ):
                raise ValueError("unsupported transformation")
        draft = routes | patch
        append(db, "proposed", name, patch)
        if after_proposal:
            after_proposal()
        failures = evaluate(plan, draft, [*accepted, name])
        status = "rejected" if failures else "accepted"
        append(db, status, name, failures or patch)
        return {"status": status, "feature": name, "failures": failures}
