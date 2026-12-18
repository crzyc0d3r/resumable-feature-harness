"""Crash-safe resumption of an interrupted normalizer delivery run.

An unattended delivery run keeps getting killed: sometimes while the generator
is still thinking, sometimes after it has written a draft but before the
evaluator returns. Every restart is a fresh ``harness.session.step`` call on
the same SQLite file, exactly like a new process.

The harness runs each session in one transaction, so a crash discards the
draft and the next session replays only accepted revisions. The baseline is a
checkpointed in-place loop: it persists accepted features, but applies drafts
directly to the working routes before evaluation and has nothing to roll back
when the process dies. Both sides share the crash schedule, the seeded
proposals and the full-suite evaluator; only transactional drafting differs.
"""
import copy
import json
import random
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.manifest import read_plan
from harness.session import evaluate, step

from . import _common

SLUG = "interrupted_delivery"
TITLE = "Crash-safe resumption of an interrupted delivery run"
SUMMARY = ("Resume a crash-prone overnight rollout from the durable event log, accept each "
           "feature exactly once, refuse edited acceptance criteria, and compare against an "
           "in-place checkpoint loop that leaks half-finished drafts.")

DEFAULTS = {"seed": 11, "crash_rate": 0.3, "generator_failure_rate": 0.1, "wrong_rate": 0.2,
            "collateral_rate": 0.3, "max_sessions": 120, "tamper_check": True}


class SimulatedCrash(Exception):
    """Raised to emulate the process dying at a given stage."""


def _settings(seed, crash_rate, generator_failure_rate, wrong_rate, collateral_rate,
              max_sessions, tamper_check):
    if not isinstance(tamper_check, bool):
        raise TypeError("tamper_check must be a bool")
    return {
        "seed": _common.check_int("seed", seed, -(2 ** 63), 2 ** 63 - 1),
        "crash_rate": _common.check_rate("crash_rate", crash_rate),
        "generator_failure_rate": _common.check_rate("generator_failure_rate",
                                                     generator_failure_rate),
        "wrong_rate": _common.check_rate("wrong_rate", wrong_rate),
        "collateral_rate": _common.check_rate("collateral_rate", collateral_rate, high=1.0),
        "max_sessions": _common.check_int("max_sessions", max_sessions, 1, _common.MAX_SESSIONS),
        "tamper_check": tamper_check,
    }


def crash_schedule(seed, session):
    """Return ``(generator_draw, after_proposal_draw)`` for a session index."""
    rng = random.Random(f"{seed}|crash|{session}")
    return rng.random(), rng.random()


def _proposer(catalog, cfg):
    return _common.FallibleProposer({r["id"]: r["recipe"] for r in catalog}, seed=cfg["seed"],
                                    wrong_rate=cfg["wrong_rate"],
                                    collateral_rate=cfg["collateral_rate"])


def _tampered(catalog):
    """Edit one expected output, as an operator might to force a failing feature through."""
    edited = copy.deepcopy(catalog)
    edited[-1]["cases"][0][1] = edited[-1]["cases"][0][1] + " (edited)"
    return edited


def audit_log(events):
    """Check the event log: one plan row, verdict after every proposal, once-only accepts."""
    kinds = [k for k, _, _ in events]
    orphans = 0
    for i, (kind, feature, _) in enumerate(events):
        if kind == "proposed":
            nxt = events[i + 1] if i + 1 < len(events) else None
            if nxt is None or nxt[0] not in ("accepted", "rejected") or nxt[1] != feature:
                orphans += 1
    accepts = {}
    for kind, feature, _ in events:
        if kind == "accepted":
            accepts[feature] = accepts.get(feature, 0) + 1
    return {
        "plan_rows": kinds.count("plan"),
        "proposed": kinds.count("proposed"),
        "accepted": kinds.count("accepted"),
        "rejected": kinds.count("rejected"),
        "orphan_proposals": orphans,
        "accepts_per_feature": dict(sorted(accepts.items())),
    }


def run_harness(catalog, manifest, tampered_manifest, database, cfg):
    proposer = _proposer(catalog, cfg)
    accepted, timeline = [], []
    crashes = {"generator": 0, "after_proposal": 0}
    tamper = {"attempted": False, "refused": False, "error": None}
    confirmed = False
    for session in range(cfg["max_sessions"]):
        gen_draw, crash_draw = crash_schedule(cfg["seed"], session)

        def generator(name, gen_draw=gen_draw):
            if gen_draw < cfg["generator_failure_rate"]:
                raise SimulatedCrash("generator")
            return proposer.propose(name, accepted)

        def die():
            raise SimulatedCrash("after_proposal")

        hook = die if crash_draw < cfg["crash_rate"] else None
        try:
            outcome = step(database, manifest, generator, after_proposal=hook)
        except SimulatedCrash as exc:
            stage = str(exc)
            crashes[stage] += 1
            timeline.append({"session": session + 1, "event": f"crash:{stage}"})
            continue
        if outcome["status"] == "complete":
            confirmed = True
            timeline.append({"session": session + 1, "event": "complete"})
            break
        timeline.append({"session": session + 1, "event": outcome["status"],
                         "feature": outcome["feature"]})
        if outcome["status"] == "accepted":
            accepted.append(outcome["feature"])
        if cfg["tamper_check"] and not tamper["attempted"]:
            tamper["attempted"] = True
            try:
                step(database, tampered_manifest, generator)
            except ValueError as exc:
                tamper["refused"] = True
                tamper["error"] = str(exc)
    events_before = _common.read_events(database)
    repeat = step(database, manifest) if confirmed else None
    events_after = _common.read_events(database)
    plan = read_plan(manifest)
    routes, accepted_log = _common.replay_database(database)
    audit = audit_log(events_after)
    return {
        "confirmed_complete": confirmed,
        "sessions_started": sum(1 for t in timeline if t["event"] != "complete"),
        "crashes": crashes,
        "discarded_drafts": crashes["after_proposal"],
        "accepted_order": list(accepted_log),
        "idempotent_after_complete": (repeat == {"status": "complete", "accepted": accepted_log}
                                      and events_before == events_after),
        "tamper": tamper,
        "audit": audit,
        "shipped_broken_features": sorted({f["feature"] for f in
                                           evaluate(plan, routes, accepted_log)}),
        "final_routes": {k: list(v) for k, v in sorted(routes.items())},
        "proposer": dict(proposer.stats),
        "timeline": timeline,
    }


def run_baseline(catalog, plan, cfg):
    """Checkpointed in-place loop sharing the crash schedule and proposals."""
    proposer = _proposer(catalog, cfg)
    routes, accepted, sessions = {}, [], 0
    leaked, rejected, blocked_by_leak = 0, 0, 0
    crashes = {"generator": 0, "after_proposal": 0}
    for session in range(cfg["max_sessions"]):
        if len(accepted) == len(plan):
            break
        sessions += 1
        gen_draw, crash_draw = crash_schedule(cfg["seed"], session)
        if gen_draw < cfg["generator_failure_rate"]:
            crashes["generator"] += 1
            continue
        name = _common.next_feature(plan, accepted)
        start = dict(routes)
        routes.update(proposer.propose(name, accepted))
        if crash_draw < cfg["crash_rate"]:
            crashes["after_proposal"] += 1
            leaked += 1
            continue
        failures = evaluate(plan, routes, [*accepted, name])
        if failures:
            rejected += 1
            if evaluate(plan, start, accepted):
                blocked_by_leak += 1
            routes = start
        else:
            accepted.append(name)
    broken = sorted({f["feature"] for f in evaluate(plan, routes, accepted)})
    return {
        "completed": len(accepted) == len(plan),
        "sessions_started": sessions,
        "crashes": crashes,
        "leaked_drafts": leaked,
        "rejections": rejected,
        "rejections_on_corrupted_baseline": blocked_by_leak,
        "accepted_order": list(accepted),
        "accepted_features": len(accepted),
        "broken_accepted_features": broken,
        "final_routes": {k: list(v) for k, v in sorted(routes.items())},
        "proposer": dict(proposer.stats),
    }


def run(features=None, *, seed=DEFAULTS["seed"], crash_rate=DEFAULTS["crash_rate"],
        generator_failure_rate=DEFAULTS["generator_failure_rate"],
        wrong_rate=DEFAULTS["wrong_rate"], collateral_rate=DEFAULTS["collateral_rate"],
        max_sessions=DEFAULTS["max_sessions"], tamper_check=DEFAULTS["tamper_check"]):
    """Run the crash-prone delivery through the harness and the in-place baseline."""
    cfg = _settings(seed, crash_rate, generator_failure_rate, wrong_rate, collateral_rate,
                    max_sessions, tamper_check)
    catalog = _common.validate_catalog(
        _common.default_catalog() if features is None else features)
    with TemporaryDirectory(prefix="resume-") as scratch:
        folder = Path(scratch)
        manifest = _common.write_manifest(catalog, folder / "plan.json")
        tampered = _common.write_manifest(_tampered(catalog), folder / "plan-edited.json")
        plan = read_plan(manifest)
        harness = run_harness(catalog, manifest, tampered, folder / "progress.db", cfg)
    baseline = run_baseline(catalog, plan, cfg)
    audit = harness["audit"]
    metrics = {
        "features": len(catalog),
        "harness_confirmed_complete": harness["confirmed_complete"],
        "harness_sessions_started": harness["sessions_started"],
        "harness_crashes": sum(harness["crashes"].values()),
        "harness_discarded_drafts": harness["discarded_drafts"],
        "harness_orphan_proposals": audit["orphan_proposals"],
        "harness_max_accepts_per_feature": max(audit["accepts_per_feature"].values(), default=0),
        "harness_shipped_broken_features": len(harness["shipped_broken_features"]),
        "harness_tamper_refused": harness["tamper"]["refused"],
        "baseline_completed": baseline["completed"],
        "baseline_sessions_started": baseline["sessions_started"],
        "baseline_leaked_drafts": baseline["leaked_drafts"],
        "baseline_accepted_features": baseline["accepted_features"],
        "baseline_rejections_on_corrupted_baseline": baseline["rejections_on_corrupted_baseline"],
    }
    return json.loads(json.dumps({"slug": SLUG, "title": TITLE, "summary": SUMMARY,
                                  "metrics": metrics,
                                  "result": {"settings": cfg, "harness": harness,
                                             "baseline": baseline}}))
