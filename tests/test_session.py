from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from harness.__main__ import PLAN
from harness.session import step
from harness.manifest import read_plan


class SessionTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(dir=".")
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "service.db"
        self.path = self.db.with_suffix(".json")
        self.features = json.loads(PLAN.read_text(encoding="utf-8"))

    def events(self):
        with closing(sqlite3.connect(self.db)) as db:
            return list(db.execute("SELECT kind,feature,payload FROM events ORDER BY id"))

    def test_priority_ties_and_dependency(self):
        order = [step(self.db, PLAN)["feature"] for _ in range(3)]
        self.assertEqual(order, ["clean", "slug", "label"])
        self.assertEqual(step(self.db, PLAN), {"status": "complete", "accepted": order})

    def test_crash_replay(self):
        step(self.db, PLAN)
        before = self.events()
        def stop():
            raise InterruptedError
        with self.assertRaises(InterruptedError):
            step(self.db, PLAN, after_proposal=stop)
        self.assertEqual(self.events(), before)
        self.assertEqual(step(self.db, PLAN)["feature"], "slug")
        self.assertEqual([n for k,n,_ in self.events() if k == "accepted"], ["clean", "slug"])

    def test_regression_then_retry(self):
        step(self.db, PLAN)
        result = step(self.db, PLAN, lambda n: {n: ["collapse", "lower"], "clean": ["lower"]})
        self.assertEqual(result["status"], "rejected")
        self.assertEqual({f["feature"] for f in result["failures"]}, {"clean"})
        self.assertEqual(json.loads(self.events()[-1][2]), result["failures"])
        self.assertEqual(step(self.db, PLAN)["status"], "accepted")

    def test_frozen_contract(self):
        step(self.db, PLAN)
        self.features[0]["cases"][0][1] = "different"
        self.path.write_text(json.dumps(self.features), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "changed"):
            step(self.db, self.path)

    def test_bad_manifest(self):
        for key, value in [("priority", True), ("id", "slug"), ("cases", []),
                           ("dependencies", ["missing"]), ("dependencies", ["slug"])]:
            rows = [*self.features[:2], self.features[2] | {key: value}]
            self.path.write_text(json.dumps(rows), encoding="utf-8")
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                read_plan(self.path)

    def test_unknown_operation(self):
        with self.assertRaises(ValueError):
            step(self.db, PLAN, lambda n: {n: ["unknown"]})

    def test_two_callers_serialize(self):
        with ThreadPoolExecutor(2) as pool:
            states = list(pool.map(lambda _: step(self.db, PLAN), range(2)))
        self.assertEqual({s["feature"] for s in states}, {"clean", "slug"})
