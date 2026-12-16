"""One SQLite transaction per session. The log is the source of truth."""
from contextlib import closing, contextmanager
from dataclasses import asdict
import json
import sqlite3


@contextmanager
def journal(path, plan):
    snapshot = json.dumps({k: asdict(v) for k, v in plan.items()}, sort_keys=True)
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS events "
                   "(id INTEGER PRIMARY KEY, kind TEXT, feature TEXT, payload TEXT)")
        initial = db.execute("SELECT kind,payload FROM events ORDER BY id LIMIT 1").fetchone()
        if initial is None:
            db.execute("INSERT INTO events(kind,payload) VALUES('plan',?)", (snapshot,))
        elif initial != ("plan", snapshot):
            raise ValueError("manifest changed since initialization")
        yield db


def replay(db):
    routes, accepted = {}, []
    for name, payload in db.execute(
        "SELECT feature,payload FROM events WHERE kind='accepted' ORDER BY id"
    ):
        accepted.append(name)
        routes.update(json.loads(payload))
    return routes, accepted


def append(db, kind, name, payload):
    db.execute("INSERT INTO events(kind,feature,payload) VALUES(?,?,?)",
               (kind, name, json.dumps(payload, sort_keys=True)))
