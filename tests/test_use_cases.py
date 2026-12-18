"""Tests for the practical use cases and their benchmark harness.

The oracle below re-implements the four text operations independently of
``harness.session`` so a broken core operation cannot pass by agreeing with
itself.
"""
import copy
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from harness.manifest import read_plan
from harness.session import step

from benchmarks import bench_use_cases as bench
from use_cases import _common, interrupted_delivery as resume, regression_gated_rollout as rollout
from use_cases import run_all

ROOT = Path(__file__).resolve().parents[1]
ORACLE = {"trim": lambda s: s.strip(), "upper": lambda s: s.upper(),
          "lower": lambda s: s.lower(), "collapse": lambda s: " ".join(s.split())}
ORDER = ["strip_padding", "email_key", "city_key", "country_code", "display_name", "sku_code"]


def oracle_apply(recipe, text):
    for op in recipe:
        text = ORACLE[op](text)
    return text


def oracle_broken(catalog, routes, accepted):
    """Features in ``accepted`` whose cases fail under ``routes`` (independent check)."""
    by_id = {row["id"]: row for row in catalog}
    return sorted(name for name in accepted
                  if any(oracle_apply(routes[name], i) != o for i, o in by_id[name]["cases"]))


def small_catalog():
    return [
        {"id": "trim_name", "priority": 10, "dependencies": [], "recipe": ["trim"],
         "cases": [[" Ann ", "Ann"], ["B  c ", "B  c"]]},
        {"id": "name_key", "priority": 20, "dependencies": ["trim_name"],
         "recipe": ["collapse", "lower"], "cases": [[" Ann  Lee", "ann lee"]]},
    ]


def clean_env(seed):
    env = {k: v for k, v in os.environ.items()
           if not any(s in k.upper() for s in ("API_KEY", "TOKEN", "SECRET"))}
    env.update({"PYTHONHASHSEED": str(seed), "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"})
    return env


ROLLOUT = rollout.run()
RESUME = resume.run()


class CatalogValidationTests(unittest.TestCase):
    def test_default_catalog_is_valid_and_copied(self):
        catalog = _common.default_catalog()
        self.assertEqual(_common.validate_catalog(catalog), catalog)
        self.assertEqual([r["id"] for r in catalog], ["strip_padding", "email_key",
                                                       "country_code", "city_key",
                                                       "display_name", "sku_code"])
        catalog[0]["cases"][0][1] = "tampered"
        catalog[0]["dependencies"].append("x")
        self.assertEqual(_common.DEFAULT_CATALOG[0]["cases"][0][1], "alice@example.com")
        self.assertEqual(_common.DEFAULT_CATALOG[0]["dependencies"], [])
        self.assertEqual(_common.default_catalog()[0]["cases"][0][1], "alice@example.com")

    def test_validate_returns_isolated_copy(self):
        source = small_catalog()
        snapshot = copy.deepcopy(source)
        result = _common.validate_catalog(source)
        result[0]["cases"][0][0] = "changed"
        result[1]["dependencies"].clear()
        self.assertEqual(source, snapshot)
        source[0]["recipe"].append("upper")
        self.assertEqual(result[0]["recipe"], ["trim"])

    def test_tuple_inputs_are_normalized_to_lists(self):
        row = {"id": "a", "priority": 5, "dependencies": (), "recipe": ("trim",),
               "cases": ((" x ", "x"),)}
        self.assertEqual(_common.validate_catalog((row,)),
                         [{"id": "a", "priority": 5, "dependencies": [], "recipe": ["trim"],
                           "cases": [[" x ", "x"]]}])

    def test_each_single_violation_is_reported(self):
        def mutate(index, key, value):
            rows = small_catalog()
            rows[index][key] = value
            return rows

        cases = [
            (mutate(0, "id", "Trim"), ValueError, "invalid id 'Trim'"),
            (mutate(0, "id", " trim"), ValueError, "invalid id ' trim'"),
            (mutate(0, "id", ""), ValueError, "invalid id ''"),
            (mutate(0, "id", ["trim"]), ValueError, r"invalid id \['trim'\]"),
            (mutate(1, "id", "trim_name"), ValueError, "duplicate feature id 'trim_name'"),
            (mutate(0, "priority", True), ValueError, "priority must be an int from 1 to 100"),
            (mutate(0, "priority", 0), ValueError, "priority must be an int from 1 to 100"),
            (mutate(0, "priority", 101), ValueError, "priority must be an int from 1 to 100"),
            (mutate(0, "priority", 5.0), ValueError, "priority must be an int from 1 to 100"),
            (mutate(0, "priority", float("nan")), ValueError, "priority must be an int"),
            (mutate(1, "dependencies", "trim_name"), TypeError, "dependencies must be a list"),
            (mutate(1, "dependencies", [3]), TypeError, "dependencies must be strings"),
            (mutate(1, "dependencies", ["trim_name", "trim_name"]), ValueError,
             "lists a dependency twice"),
            (mutate(1, "dependencies", ["name_key"]), ValueError, "depends on itself"),
            (mutate(1, "dependencies", ["ghost"]), ValueError, "depends on unknown 'ghost'"),
            (mutate(0, "dependencies", ["name_key"]), ValueError, "contain a cycle"),
            (mutate(0, "recipe", []), ValueError, "recipe must list known operations"),
            (mutate(0, "recipe", ["strip"]), ValueError, "recipe must list known operations"),
            (mutate(0, "recipe", "trim"), TypeError, "recipe must be a list"),
            (mutate(0, "cases", []), ValueError, "needs at least one case"),
            (mutate(0, "cases", [[" a ", "a", "b"]]), ValueError, r"\[input, expected\]"),
            (mutate(0, "cases", [[" a ", 1]]), ValueError, r"\[input, expected\]"),
            (mutate(0, "cases", [" a "]), TypeError, "case must be a list"),
            (mutate(0, "cases", [[" a ", "a"], [" a ", "a"]]), ValueError,
             "repeats a case input"),
            (mutate(1, "dependencies", [["trim_name"]]), TypeError, "dependencies must be strings"),
            (mutate(0, "recipe", [["trim"]]), ValueError, "recipe must list known operations"),
            (mutate(0, "cases", [[[" a "], "a"]]), ValueError, r"\[input, expected\]"),
            (mutate(0, "cases", [[" a ", " a "]]), ValueError,
             "reference recipe for 'trim_name' fails case 0"),
        ]
        for rows, exc, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(exc, message):
                    _common.validate_catalog(rows)

    def test_container_level_violations(self):
        extra = small_catalog()
        extra[0]["owner"] = "ops"
        missing = small_catalog()
        del missing[1]["recipe"]
        cases = [
            ([], ValueError, "must not be empty"),
            ((row for row in small_catalog()), TypeError, "must be a list or tuple"),
            ({"id": "a"}, TypeError, "must be a list or tuple"),
            ("trim_name", TypeError, "must be a list or tuple"),
            (None, TypeError, "must be a list or tuple"),
            ([["id", "a"]], TypeError, "feature 0 must be a dict"),
            (extra, ValueError, "feature 0 must have exactly the keys"),
            (missing, ValueError, "feature 1 must have exactly the keys"),
            ([small_catalog()[0]] * 2, ValueError, "duplicate feature id"),
        ]
        for rows, exc, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(exc, message):
                    _common.validate_catalog(rows)
        too_many = [{"id": f"f{i}", "priority": 1, "dependencies": [], "recipe": ["trim"],
                     "cases": [["x", "x"]]} for i in range(_common.MAX_FEATURES + 1)]
        with self.assertRaisesRegex(ValueError, "at most 400"):
            _common.validate_catalog(too_many)

    def test_numeric_parameter_checks(self):
        self.assertEqual(_common.check_rate("r", 0), 0.0)
        self.assertEqual(_common.check_rate("r", 0.95), 0.95)
        for value, exc, message in [(True, TypeError, "real number"),
                                    ("0.3", TypeError, "real number"),
                                    (None, TypeError, "real number"),
                                    (float("nan"), ValueError, "finite"),
                                    (float("inf"), ValueError, "finite"),
                                    (-0.01, ValueError, "between 0 and 0.95"),
                                    (0.96, ValueError, "between 0 and 0.95")]:
            with self.subTest(value=value), self.assertRaisesRegex(exc, message):
                _common.check_rate("r", value)
        for value, exc in [(True, TypeError), (1.0, TypeError), ("3", TypeError),
                           (0, ValueError), (11, ValueError)]:
            with self.subTest(value=value), self.assertRaises(exc):
                _common.check_int("n", value, 1, 10)

    def test_recipe_space_and_synthetic_catalog(self):
        self.assertEqual(len(_common.RECIPE_SPACE), 16)
        self.assertEqual(len(set(_common.RECIPE_SPACE)), 16)
        first = _common.synthetic_catalog(4, 1)
        self.assertEqual(first, _common.synthetic_catalog(4, 1))
        self.assertEqual([r["id"] for r in first], ["rule_000", "rule_001", "rule_002",
                                                    "rule_003"])
        self.assertEqual(first[1]["dependencies"], ["rule_000"])
        self.assertEqual(first[1]["cases"][0], ["Rio  de Janeiro ", "rio de janeiro"])
        for row in _common.synthetic_catalog(32, 7):
            for text, expected in row["cases"]:
                self.assertEqual(oracle_apply(row["recipe"], text), expected)
            self.assertTrue(all(dep < row["id"] for dep in row["dependencies"]))
        for bad, exc in [(0, ValueError), (True, TypeError), (401, ValueError)]:
            with self.subTest(size=bad), self.assertRaises(exc):
                _common.synthetic_catalog(bad, 1)


class ProposerAndSelectionTests(unittest.TestCase):
    def test_proposer_is_seeded_per_feature_attempt(self):
        def make():
            return _common.FallibleProposer({"a": ["trim"], "b": ["upper"]}, seed=3,
                                            wrong_rate=0.5, collateral_rate=0.5)
        first = make()
        got = [first.propose("a", []) for _ in range(3)] + [first.propose("b", ["a"])
                                                            for _ in range(3)]
        self.assertEqual(got, [{"a": ["trim", "collapse"]}, {"a": ["upper", "lower"]},
                               {"a": ["upper", "collapse"]}, {"b": ["lower", "upper"]},
                               {"b": ["upper"], "a": ["collapse", "lower"]},
                               {"b": ["upper"], "a": ["upper", "collapse"]}])
        self.assertEqual(first.stats, {"proposals": 6, "wrong_recipes": 4,
                                       "collateral_edits": 2})
        second = make()
        second.propose("b", ["a"])
        self.assertEqual(second.propose("a", []), {"a": ["trim", "collapse"]})

    def test_reliable_proposer_and_no_collateral_without_accepted(self):
        reference = {r["id"]: r["recipe"] for r in _common.default_catalog()}
        proposer = _common.FallibleProposer(reference, seed=1, wrong_rate=0.0,
                                            collateral_rate=1.0)
        for name, recipe in reference.items():
            self.assertEqual(proposer.propose(name, []), {name: recipe})
        patch = proposer.propose("sku_code", ["email_key"])
        self.assertEqual(patch["sku_code"], ["collapse", "upper"])
        self.assertNotEqual(patch["email_key"], ["trim", "lower"])
        self.assertIn(tuple(patch["email_key"]), _common.RECIPE_SPACE)

    def test_proposals_do_not_alias_reference(self):
        proposer = _common.FallibleProposer({"a": ["trim"]}, seed=0, wrong_rate=0.0,
                                            collateral_rate=0.0)
        proposer.propose("a", [])["a"].append("upper")
        self.assertEqual(proposer.propose("a", []), {"a": ["trim"]})

    def test_next_feature_matches_harness_selection(self):
        catalog = _common.default_catalog()
        with TemporaryDirectory() as tmp:
            manifest = _common.write_manifest(catalog, Path(tmp) / "plan.json")
            plan = read_plan(manifest)
            recipes = {r["id"]: r["recipe"] for r in catalog}
            order, local = [], []
            for _ in range(len(catalog)):
                expected = _common.next_feature(plan, local)
                result = step(Path(tmp) / "p.db", manifest, lambda n: {n: recipes[n]})
                self.assertEqual(result["feature"], expected)
                order.append(result["feature"])
                local.append(expected)
        self.assertEqual(order, ORDER)

    def test_audit_log_detects_orphans_and_double_accepts(self):
        events = [("plan", None, "{}"), ("proposed", "a", "{}"), ("accepted", "a", "{}"),
                  ("proposed", "b", "{}"), ("rejected", "a", "[]"), ("proposed", "b", "{}"),
                  ("accepted", "b", "{}"), ("accepted", "b", "{}"), ("proposed", "c", "{}")]
        self.assertEqual(resume.audit_log(events), {
            "plan_rows": 1, "proposed": 4, "accepted": 3, "rejected": 1,
            "orphan_proposals": 2, "accepts_per_feature": {"a": 1, "b": 2}})


class RegressionGatedRolloutTests(unittest.TestCase):
    def test_default_metrics(self):
        self.assertEqual(ROLLOUT["slug"], "regression_gated_rollout")
        self.assertEqual(ROLLOUT["metrics"], {
            "features": 6, "harness_confirmed_complete": True, "harness_delivery_sessions": 8,
            "harness_rejections": 2, "harness_regressions_blocked": 2,
            "harness_shipped_broken_features": 0, "baseline_reported_complete": True,
            "baseline_delivery_sessions": 6, "baseline_shipped_broken_features": 2,
            "baseline_shipped_failing_cases": 4})

    def test_harness_session_log_blocks_collateral_regressions(self):
        h = ROLLOUT["result"]["harness"]
        self.assertEqual([(s["feature"], s["status"], s["failed_features"])
                          for s in h["sessions"]], [
            ("strip_padding", "accepted", []), ("email_key", "accepted", []),
            ("city_key", "accepted", []), ("country_code", "accepted", []),
            ("display_name", "rejected", ["email_key"]), ("display_name", "accepted", []),
            ("sku_code", "rejected", ["display_name"]), ("sku_code", "accepted", [])])
        self.assertEqual([s["failing_cases"] for s in h["sessions"]], [0, 0, 0, 0, 2, 0, 2, 0])
        self.assertEqual(h["own_case_rejections"], 0)
        self.assertEqual(h["proposer"], {"proposals": 8, "wrong_recipes": 1,
                                         "collateral_edits": 2})
        self.assertEqual(h["accepted_order"], ORDER)

    def test_harness_final_routes_pass_independent_oracle(self):
        h = ROLLOUT["result"]["harness"]
        self.assertEqual(h["final_routes"], {
            "city_key": ["collapse", "lower"], "country_code": ["trim", "upper"],
            "display_name": ["trim", "collapse"], "email_key": ["trim", "lower"],
            "sku_code": ["collapse", "upper"], "strip_padding": ["trim"]})
        catalog = _common.default_catalog()
        self.assertEqual(oracle_broken(catalog, h["final_routes"], h["accepted_order"]), [])
        self.assertEqual(h["shipped_broken_features"], [])
        deps = {r["id"]: r["dependencies"] for r in catalog}
        for position, name in enumerate(h["accepted_order"]):
            self.assertTrue(set(deps[name]) <= set(h["accepted_order"][:position]), name)

    def test_self_graded_baseline_ships_regressions(self):
        b = ROLLOUT["result"]["baseline"]
        self.assertTrue(b["reported_complete"])
        self.assertEqual(b["accepted_order"], ORDER)
        self.assertEqual(b["shipped_broken_features"], ["display_name", "email_key"])
        self.assertEqual(b["final_routes"]["email_key"], ["collapse", "trim"])
        self.assertEqual(b["final_routes"]["display_name"], ["collapse", "upper"])
        self.assertEqual(oracle_broken(_common.default_catalog(), b["final_routes"],
                                       b["accepted_order"]), ["display_name", "email_key"])
        self.assertEqual(b["proposer"], {"proposals": 6, "wrong_recipes": 0,
                                         "collateral_edits": 2})

    def test_gate_is_the_only_difference_without_noise(self):
        clean = rollout.run(wrong_rate=0, collateral_rate=0)
        h, b = clean["result"]["harness"], clean["result"]["baseline"]
        self.assertEqual(h["accepted_order"], ORDER)
        self.assertEqual(b["accepted_order"], ORDER)
        self.assertEqual(h["final_routes"], b["final_routes"])
        self.assertEqual(clean["metrics"]["harness_delivery_sessions"], 6)
        self.assertEqual(clean["metrics"]["baseline_shipped_broken_features"], 0)

    def test_seed_sweep_harness_never_ships_regressions(self):
        baseline_broken = []
        for seed in range(10):
            metrics = rollout.run(seed=seed)["metrics"]
            self.assertTrue(metrics["harness_confirmed_complete"], seed)
            self.assertEqual(metrics["harness_shipped_broken_features"], 0, seed)
            baseline_broken.append(metrics["baseline_shipped_broken_features"])
        self.assertEqual(baseline_broken, [0, 1, 0, 1, 1, 4, 2, 2, 0, 0])

    def test_session_budget_stops_early(self):
        short = rollout.run(max_sessions=3)
        self.assertFalse(short["metrics"]["harness_confirmed_complete"])
        self.assertEqual(short["metrics"]["harness_delivery_sessions"], 3)
        self.assertEqual(short["result"]["harness"]["accepted_order"], ORDER[:3])
        self.assertEqual(short["metrics"]["baseline_reported_complete"], False)
        self.assertEqual(short["result"]["baseline"]["accepted_order"], ORDER[:3])
        exact = rollout.run(wrong_rate=0, collateral_rate=0, max_sessions=6)
        self.assertEqual(exact["result"]["harness"]["accepted_order"], ORDER)
        self.assertFalse(exact["metrics"]["harness_confirmed_complete"])
        confirmed = rollout.run(wrong_rate=0, collateral_rate=0, max_sessions=7)
        self.assertTrue(confirmed["metrics"]["harness_confirmed_complete"])
        self.assertEqual(confirmed["metrics"]["harness_delivery_sessions"], 6)

    def test_custom_catalog(self):
        result = rollout.run(small_catalog())
        self.assertEqual(result["metrics"]["features"], 2)
        self.assertEqual(result["result"]["harness"]["accepted_order"],
                         ["trim_name", "name_key"])
        self.assertEqual(result["result"]["harness"]["final_routes"],
                         {"name_key": ["collapse", "lower"], "trim_name": ["trim"]})

    def test_invalid_arguments(self):
        for kwargs, exc, message in [
            ({"seed": True}, TypeError, "seed must be an int"),
            ({"seed": 1.5}, TypeError, "seed must be an int"),
            ({"wrong_rate": float("nan")}, ValueError, "wrong_rate must be finite"),
            ({"wrong_rate": 1.0}, ValueError, "wrong_rate must be between 0 and 0.95"),
            ({"collateral_rate": 1.5}, ValueError, "collateral_rate must be between 0 and 1"),
            ({"collateral_rate": False}, TypeError, "collateral_rate must be a real number"),
            ({"max_sessions": 0}, ValueError, "max_sessions must be between"),
            ({"max_sessions": True}, TypeError, "max_sessions must be an int"),
        ]:
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(exc, message):
                rollout.run(**kwargs)
        with self.assertRaisesRegex(TypeError, "must be a list or tuple"):
            rollout.run(row for row in small_catalog())
        with self.assertRaisesRegex(ValueError, "must not be empty"):
            rollout.run([])

    def test_repeat_and_mutation_isolation(self):
        features = small_catalog()
        snapshot = copy.deepcopy(features)
        first = rollout.run(features)
        self.assertEqual(features, snapshot)
        first["result"]["harness"]["final_routes"]["trim_name"].append("upper")
        first["result"]["harness"]["sessions"][0]["failed_features"].append("x")
        first["metrics"]["features"] = 99
        self.assertEqual(rollout.run(features), rollout.run(copy.deepcopy(snapshot)))
        again = rollout.run()
        self.assertEqual(again, ROLLOUT)
        again["result"]["baseline"]["final_routes"]["email_key"].clear()
        self.assertEqual(rollout.run(), ROLLOUT)


class InterruptedDeliveryTests(unittest.TestCase):
    def test_default_metrics(self):
        self.assertEqual(RESUME["slug"], "interrupted_delivery")
        self.assertEqual(RESUME["metrics"], {
            "features": 6, "harness_confirmed_complete": True, "harness_sessions_started": 18,
            "harness_crashes": 9, "harness_discarded_drafts": 7, "harness_orphan_proposals": 0,
            "harness_max_accepts_per_feature": 1, "harness_shipped_broken_features": 0,
            "harness_tamper_refused": True, "baseline_completed": False,
            "baseline_sessions_started": 120, "baseline_leaked_drafts": 44,
            "baseline_accepted_features": 4, "baseline_rejections_on_corrupted_baseline": 66})

    def test_event_log_is_once_only_and_drafts_discarded(self):
        h = RESUME["result"]["harness"]
        self.assertEqual(h["audit"], {
            "plan_rows": 1, "proposed": 9, "accepted": 6, "rejected": 3, "orphan_proposals": 0,
            "accepts_per_feature": {name: 1 for name in sorted(ORDER)}})
        self.assertEqual(h["crashes"], {"after_proposal": 7, "generator": 2})
        # Every proposal made is either committed with a verdict or discarded by a crash.
        self.assertEqual(h["proposer"]["proposals"],
                         h["audit"]["proposed"] + h["crashes"]["after_proposal"])
        self.assertEqual(h["proposer"], {"proposals": 16, "wrong_recipes": 4,
                                         "collateral_edits": 4})
        self.assertTrue(h["idempotent_after_complete"])
        self.assertEqual(h["accepted_order"], ORDER)

    def test_timeline(self):
        events = [t["event"] for t in RESUME["result"]["harness"]["timeline"]]
        self.assertEqual(events, [
            "accepted", "accepted", "crash:generator", "rejected", "crash:after_proposal",
            "accepted", "accepted", "crash:after_proposal", "crash:after_proposal",
            "crash:after_proposal", "crash:generator", "crash:after_proposal",
            "crash:after_proposal", "crash:after_proposal", "rejected", "rejected", "accepted",
            "accepted", "complete"])
        self.assertEqual(RESUME["result"]["harness"]["timeline"][-1]["session"], 19)

    def test_tampered_criteria_are_refused(self):
        tamper = RESUME["result"]["harness"]["tamper"]
        self.assertEqual(tamper, {"attempted": True, "refused": True,
                                  "error": "manifest changed since initialization"})
        off = resume.run(tamper_check=False)["result"]["harness"]["tamper"]
        self.assertEqual(off, {"attempted": False, "refused": False, "error": None})

    def test_harness_routes_pass_independent_oracle(self):
        h = RESUME["result"]["harness"]
        self.assertEqual(h["final_routes"]["country_code"], ["upper", "collapse"])
        self.assertEqual(oracle_broken(_common.default_catalog(), h["final_routes"],
                                       h["accepted_order"]), [])
        self.assertEqual(h["shipped_broken_features"], [])

    def test_in_place_baseline_is_poisoned_by_leaked_drafts(self):
        b = RESUME["result"]["baseline"]
        self.assertFalse(b["completed"])
        self.assertEqual(b["accepted_order"], ORDER[:4])
        self.assertEqual(b["leaked_drafts"], 44)
        self.assertEqual(b["crashes"], {"after_proposal": 44, "generator": 5})
        self.assertEqual(b["rejections"], 67)
        self.assertEqual(b["rejections_on_corrupted_baseline"], 66)
        self.assertEqual(b["broken_accepted_features"], ["city_key", "email_key", "strip_padding"])
        self.assertEqual(oracle_broken(_common.default_catalog(), b["final_routes"],
                                       b["accepted_order"]),
                         ["city_key", "email_key", "strip_padding"])

    def test_without_crashes_both_paths_agree(self):
        calm = resume.run(crash_rate=0, generator_failure_rate=0)
        h, b = calm["result"]["harness"], calm["result"]["baseline"]
        self.assertEqual(h["accepted_order"], b["accepted_order"])
        self.assertEqual(h["final_routes"], b["final_routes"])
        self.assertEqual(calm["metrics"]["harness_sessions_started"], 8)
        self.assertEqual(calm["metrics"]["baseline_sessions_started"], 8)
        self.assertEqual(calm["metrics"]["baseline_leaked_drafts"], 0)
        self.assertTrue(b["completed"])

    def test_heavy_crashes_keep_log_consistent(self):
        heavy = resume.run(crash_rate=0.9, max_sessions=40)
        h = heavy["result"]["harness"]
        self.assertFalse(h["confirmed_complete"])
        self.assertFalse(h["idempotent_after_complete"])
        self.assertEqual(heavy["metrics"]["harness_crashes"], 35)
        self.assertEqual(h["audit"], {
            "plan_rows": 1, "proposed": 5, "accepted": 4, "rejected": 1, "orphan_proposals": 0,
            "accepts_per_feature": {"city_key": 1, "country_code": 1, "email_key": 1,
                                    "strip_padding": 1}})
        self.assertEqual(heavy["metrics"]["baseline_accepted_features"], 2)

    def test_crash_after_proposal_leaves_log_untouched(self):
        catalog = small_catalog()
        recipes = {r["id"]: r["recipe"] for r in catalog}
        with TemporaryDirectory() as tmp:
            manifest = _common.write_manifest(catalog, Path(tmp) / "plan.json")
            db = Path(tmp) / "p.db"
            first = step(db, manifest, lambda n: {n: recipes[n]})
            self.assertEqual(first, {"status": "accepted", "feature": "trim_name", "failures": []})
            before = _common.read_events(db)

            def crash():
                raise resume.SimulatedCrash("after_proposal")

            with self.assertRaises(resume.SimulatedCrash):
                step(db, manifest, lambda n: {n: recipes[n]}, after_proposal=crash)
            self.assertEqual(_common.read_events(db), before)
            second = step(db, manifest, lambda n: {n: recipes[n]})
            self.assertEqual(second, {"status": "accepted", "feature": "name_key", "failures": []})
            self.assertEqual(resume.audit_log(_common.read_events(db)), {
                "plan_rows": 1, "proposed": 2, "accepted": 2, "rejected": 0,
                "orphan_proposals": 0, "accepts_per_feature": {"name_key": 1, "trim_name": 1}})

    def test_single_session_budget(self):
        one = resume.run(max_sessions=1)
        self.assertFalse(one["metrics"]["harness_confirmed_complete"])
        self.assertEqual(one["result"]["harness"]["accepted_order"], ["strip_padding"])
        self.assertTrue(one["metrics"]["harness_tamper_refused"])

    def test_all_sessions_crashing_before_first_commit(self):
        crashed = resume.run(seed=1, crash_rate=0.95, generator_failure_rate=0.95, max_sessions=2)
        self.assertFalse(crashed["metrics"]["harness_confirmed_complete"])
        self.assertEqual(crashed["metrics"]["harness_sessions_started"], 2)
        self.assertEqual(crashed["metrics"]["harness_crashes"], 2)
        self.assertEqual(crashed["result"]["harness"]["accepted_order"], [])
        self.assertEqual(crashed["result"]["harness"]["audit"], {
            "plan_rows": 0, "proposed": 0, "accepted": 0, "rejected": 0,
            "orphan_proposals": 0, "accepts_per_feature": {}})
        self.assertFalse(crashed["result"]["harness"]["tamper"]["attempted"])
        self.assertEqual(crashed["metrics"]["harness_shipped_broken_features"], 0)

    def test_invalid_arguments(self):
        for kwargs, exc, message in [
            ({"tamper_check": "yes"}, TypeError, "tamper_check must be a bool"),
            ({"tamper_check": 1}, TypeError, "tamper_check must be a bool"),
            ({"crash_rate": float("inf")}, ValueError, "crash_rate must be finite"),
            ({"generator_failure_rate": -1}, ValueError, "generator_failure_rate must be between"),
            ({"wrong_rate": True}, TypeError, "wrong_rate must be a real number"),
            ({"max_sessions": True}, TypeError, "max_sessions must be an int"),
            ({"max_sessions": 20001}, ValueError, "max_sessions must be between"),
            ({"seed": None}, TypeError, "seed must be an int"),
        ]:
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(exc, message):
                resume.run(**kwargs)
        with self.assertRaisesRegex(TypeError, "feature 0 must be a dict"):
            resume.run([None])

    def test_repeat_and_mutation_isolation(self):
        again = resume.run()
        self.assertEqual(again, RESUME)
        again["result"]["harness"]["timeline"].clear()
        again["result"]["harness"]["audit"]["accepts_per_feature"]["email_key"] = 5
        again["result"]["baseline"]["final_routes"]["strip_padding"].append("trim")
        self.assertEqual(resume.run(), RESUME)


class CommandLineTests(unittest.TestCase):
    def test_use_cases_cli_json_is_hashseed_invariant(self):
        outputs = []
        for seed in (1, 42):
            proc = subprocess.run([sys.executable, "-B", "-m", "use_cases", "--json"], cwd=ROOT,
                                  env=clean_env(seed), capture_output=True, text=True,
                                  timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stderr, "")
            outputs.append(proc.stdout)
        self.assertEqual(outputs[0], outputs[1])
        report = json.loads(outputs[0])
        self.assertEqual([u["slug"] for u in report["use_cases"]],
                         ["regression_gated_rollout", "interrupted_delivery"])
        self.assertEqual(report, json.loads(json.dumps(run_all())))
        outputs[0].encode("ascii")

    def test_use_cases_text_output_and_seed_override(self):
        proc = subprocess.run([sys.executable, "-B", "-m", "use_cases", "--seed", "5"],
                              cwd=ROOT, env=clean_env(0), capture_output=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = proc.stdout.decode("ascii")
        self.assertIn("baseline_shipped_broken_features             4", text)
        self.assertEqual(run_all(seed=5)["use_cases"][0]["metrics"]["harness_rejections"], 10)
        bad = subprocess.run([sys.executable, "-B", "-m", "use_cases", "--seed", str(2 ** 70)],
                             cwd=ROOT, env=clean_env(0), capture_output=True, text=True,
                             timeout=60)
        self.assertEqual(bad.returncode, 2)
        self.assertIn("64-bit", bad.stderr)


class BenchmarkTests(unittest.TestCase):
    def test_percentiles_and_stats(self):
        self.assertEqual(bench._percentile([5.0], 0.95), 5.0)
        self.assertEqual(bench._percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.5), 3.0)
        self.assertAlmostEqual(bench._percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.95), 4.8)
        stats = bench._stats([4.0, 2.0, 2.0, 8.0])
        self.assertEqual(stats["runs"], 4)
        self.assertEqual(stats["mean_ms"], 4.0)
        self.assertEqual(stats["p50_ms"], 3.0)
        self.assertEqual(stats["min_ms"], 2.0)
        self.assertEqual(stats["ops_per_sec"], 250.0)
        self.assertGreaterEqual(stats["p95_ms"], stats["p50_ms"])

    def test_outcome_drift_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "outcome changed"):
            bench._same([{"a": 1}, {"a": 2}], ("a",), "probe")
        self.assertEqual(bench._same([{"a": 1, "b": 0}, {"a": 1, "b": 9}], ("a",), "x"),
                         {"a": 1})

    def test_rollout_scale_quality(self):
        with TemporaryDirectory() as tmp:
            row = bench._bench_rollout_scale(6, 2, 7, Path(tmp))
        self.assertEqual(row["quality"], {
            "harness_delivery_sessions": 8, "harness_rejections": 2,
            "harness_regressions_blocked": 2, "harness_shipped_failing_cases": 0,
            "baseline_delivery_sessions": 6, "baseline_shipped_broken_features": 2,
            "baseline_shipped_failing_cases": 4})
        for path in ("harness", "baseline"):
            self.assertEqual(row[path]["runs"], 2)
            self.assertGreater(row[path]["mean_ms"], 0)
            self.assertGreater(row[path]["peak_memory_kb"], 0)

    def test_cli_json_schema(self):
        proc = subprocess.run([sys.executable, "-B", "-m", "benchmarks.bench_use_cases",
                               "--json", "--runs", "1", "--seed", "7"], cwd=ROOT,
                              env=clean_env(0), capture_output=True, text=True, timeout=300)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual([b["slug"] for b in report["benchmarks"]],
                         ["regression_gated_rollout", "interrupted_delivery"])
        for entry in report["benchmarks"]:
            for key in ("mean_ms", "p50_ms", "p95_ms", "ops_per_sec", "peak_memory_kb"):
                self.assertTrue(math.isfinite(entry[key]) and entry[key] > 0, key)
            self.assertGreaterEqual(entry["p95_ms"], entry["p50_ms"])
            self.assertEqual(entry["runs"], 1)
            self.assertEqual([s["features"] for s in entry["scales"]], [6, 16, 32])
        rollout_q = report["benchmarks"][0]["quality_metrics"]
        self.assertEqual(rollout_q["seed_sweep_n6"], {
            "seeds": 20, "harness_runs_with_regressions": 0, "harness_failing_cases_total": 0,
            "baseline_runs_with_regressions": 16, "mean_extra_sessions_for_gate": 2.35})
        self.assertEqual(rollout_q["n6"]["baseline_shipped_failing_cases"], 4)
        resume_q = report["benchmarks"][1]["quality_metrics"]
        for scale in ("n6", "n16", "n32"):
            self.assertEqual(resume_q[scale]["harness_orphan_proposals"], 0)
            self.assertEqual(resume_q[scale]["harness_accepted_features"], int(scale[1:]))
        self.assertEqual(resume_q["n6"]["baseline_leaked_drafts"], 0)

    def test_cli_rejects_invalid_runs_and_api_validation(self):
        for bad in ("0", "-3", "1001"):
            proc = subprocess.run([sys.executable, "-B", "-m", "benchmarks.bench_use_cases",
                                   "--runs", bad], cwd=ROOT, env=clean_env(0),
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 2, bad)
            self.assertIn("--runs must be between 1 and 1000", proc.stderr)
        bad_seed = subprocess.run([sys.executable, "-B", "-m", "benchmarks.bench_use_cases",
                                   "--seed", str(2 ** 70)], cwd=ROOT, env=clean_env(0),
                                  capture_output=True, text=True, timeout=60)
        self.assertEqual(bad_seed.returncode, 2)
        self.assertIn("--seed must be between", bad_seed.stderr)
        with self.assertRaisesRegex(TypeError, "runs must be an int"):
            bench.run_benchmarks(runs=True)
        with self.assertRaisesRegex(TypeError, "seed must be an int"):
            bench.run_benchmarks(runs=1, seed=False)

    def test_benchmark_quality_metrics_hashseed_invariant(self):
        outputs = []
        for hash_seed in (1, 42):
            proc = subprocess.run([sys.executable, "-B", "-m", "benchmarks.bench_use_cases",
                                   "--json", "--runs", "1"], cwd=ROOT,
                                  env=clean_env(hash_seed), capture_output=True, text=True,
                                  timeout=300)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            outputs.append([(b["slug"], b["quality_metrics"]) for b in data["benchmarks"]])
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(outputs[0][1][1]["n6"]["baseline_leaked_drafts"], 44)
        self.assertEqual(outputs[0][1][1]["n6"]["baseline_completed"], False)


if __name__ == "__main__":
    unittest.main()
