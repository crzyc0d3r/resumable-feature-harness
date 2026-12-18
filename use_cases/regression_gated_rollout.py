"""Regression-gated rollout of customer-record normalizers.

A record-import service needs six field normalizers (padding removal, email
keys, country codes, city keys, display names and SKU codes). A fallible
generator proposes one change per session, sometimes with the wrong recipe and
sometimes with a "refactor" that rewrites an already accepted normalizer.

The durable harness (``harness.session.step``) accepts a change only when the
candidate's examples *and every previously accepted example* pass. The
baseline is a self-graded loop: same selection rule, same seeded proposals,
same evaluator, but it checks only the candidate's own examples before calling
the feature done. The comparison counts regressions that each approach ships.
"""
import copy
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.manifest import read_plan
from harness.session import evaluate, step

from . import _common

SLUG = "regression_gated_rollout"
TITLE = "Regression-gated rollout of record normalizers"
SUMMARY = ("Deliver six dependent customer-record normalizers with a fallible generator and "
           "show that full-suite gating ships zero regressions while self-grading ships broken "
           "features.")

DEFAULTS = {"seed": 7, "wrong_rate": 0.3, "collateral_rate": 0.35, "max_sessions": 200}


def _settings(seed, wrong_rate, collateral_rate, max_sessions):
    return {
        "seed": _common.check_int("seed", seed, -(2 ** 63), 2 ** 63 - 1),
        "wrong_rate": _common.check_rate("wrong_rate", wrong_rate),
        "collateral_rate": _common.check_rate("collateral_rate", collateral_rate, high=1.0),
        "max_sessions": _common.check_int("max_sessions", max_sessions, 1, _common.MAX_SESSIONS),
    }


def _proposer(catalog, cfg):
    return _common.FallibleProposer({r["id"]: r["recipe"] for r in catalog}, seed=cfg["seed"],
                                    wrong_rate=cfg["wrong_rate"],
                                    collateral_rate=cfg["collateral_rate"])


def run_harness(catalog, manifest, database, cfg):
    """Drive ``step`` until the harness confirms completion or the budget ends."""
    proposer = _proposer(catalog, cfg)
    accepted, log, confirmed = [], [], False
    for _ in range(cfg["max_sessions"]):
        outcome = step(database, manifest, lambda name: proposer.propose(name, accepted))
        if outcome["status"] == "complete":
            confirmed = True
            break
        failed = sorted({f["feature"] for f in outcome["failures"]})
        log.append({"session": len(log) + 1, "feature": outcome["feature"],
                    "status": outcome["status"], "failed_features": failed,
                    "failing_cases": len(outcome["failures"])})
        if outcome["status"] == "accepted":
            accepted.append(outcome["feature"])
    plan = read_plan(manifest)
    routes, accepted_log = _common.replay_database(database)
    shipped = evaluate(plan, routes, accepted_log)
    return {
        "confirmed_complete": confirmed,
        "delivery_sessions": len(log),
        "accepted_order": list(accepted_log),
        "rejections": sum(1 for s in log if s["status"] == "rejected"),
        "regressions_blocked": sum(
            1 for s in log if s["status"] == "rejected"
            and any(f != s["feature"] for f in s["failed_features"])),
        "own_case_rejections": sum(
            1 for s in log if s["status"] == "rejected" and s["feature"] in s["failed_features"]),
        "shipped_broken_features": sorted({f["feature"] for f in shipped}),
        "shipped_failing_cases": len(shipped),
        "final_routes": {k: list(v) for k, v in sorted(routes.items())},
        "proposer": dict(proposer.stats),
        "sessions": log,
    }


def run_baseline(catalog, plan, cfg):
    """Self-graded loop: accept when the candidate's own examples pass."""
    proposer = _proposer(catalog, cfg)
    routes, accepted, sessions = {}, [], 0
    while len(accepted) < len(plan) and sessions < cfg["max_sessions"]:
        name = _common.next_feature(plan, accepted)
        draft = routes | proposer.propose(name, accepted)
        sessions += 1
        if not evaluate(plan, draft, [name]):
            routes = draft
            accepted.append(name)
    shipped = evaluate(plan, routes, accepted)
    return {
        "reported_complete": len(accepted) == len(plan),
        "delivery_sessions": sessions,
        "accepted_order": list(accepted),
        "shipped_broken_features": sorted({f["feature"] for f in shipped}),
        "shipped_failing_cases": len(shipped),
        "final_routes": {k: list(v) for k, v in sorted(routes.items())},
        "proposer": dict(proposer.stats),
    }


def run(features=None, *, seed=DEFAULTS["seed"], wrong_rate=DEFAULTS["wrong_rate"],
        collateral_rate=DEFAULTS["collateral_rate"], max_sessions=DEFAULTS["max_sessions"]):
    """Run the harness and the self-graded baseline on the same catalog."""
    cfg = _settings(seed, wrong_rate, collateral_rate, max_sessions)
    catalog = _common.validate_catalog(
        _common.default_catalog() if features is None else features)
    with TemporaryDirectory(prefix="rollout-") as scratch:
        manifest = _common.write_manifest(catalog, Path(scratch) / "plan.json")
        plan = read_plan(manifest)
        harness = run_harness(catalog, manifest, Path(scratch) / "progress.db", cfg)
    baseline = run_baseline(catalog, plan, cfg)
    metrics = {
        "features": len(catalog),
        "harness_confirmed_complete": harness["confirmed_complete"],
        "harness_delivery_sessions": harness["delivery_sessions"],
        "harness_rejections": harness["rejections"],
        "harness_regressions_blocked": harness["regressions_blocked"],
        "harness_shipped_broken_features": len(harness["shipped_broken_features"]),
        "baseline_reported_complete": baseline["reported_complete"],
        "baseline_delivery_sessions": baseline["delivery_sessions"],
        "baseline_shipped_broken_features": len(baseline["shipped_broken_features"]),
        "baseline_shipped_failing_cases": baseline["shipped_failing_cases"],
    }
    return copy.deepcopy({"slug": SLUG, "title": TITLE, "summary": SUMMARY, "metrics": metrics,
                          "result": {"settings": cfg, "harness": harness,
                                     "baseline": baseline}})
