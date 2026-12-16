# Resumable feature harness

A new session needs to know what still works, which changes failed, and what it can safely attempt next. This project implements that decision for a small text service. Each session proposes at most one feature and accepts it only when its own examples and every previously accepted example pass.

## Quickstart

Use Python 3.11 or newer from the project directory. Everything runs locally with the standard library. No keys or model calls are needed.

```sh
python -B -m harness
python -B -m unittest discover -s tests -v
```

The demo accepts whitespace trimming, then rejects a text normalization change that would break trimming. It retries successfully, enables uppercase labels, and confirms completion. To stop and resume across separate processes, run this command four times with the same local path.

```sh
python -B -m harness --state progress.db
```

The first three calls accept one feature each. The fourth verifies the baseline again and returns the full list of accepted features. Use a fresh database to start a different plan.

## How recovery works

The first committed session stores a canonical copy of the plan. Each subsequent session rejects changes to that contract. A writer obtains a SQLite transaction before replaying the accepted patches, so concurrent callers see each other's committed decisions.

```mermaid
flowchart TD
    A[Validate plan and replay accepted patches] --> B{Baseline passes?}
    B -->|No| C[Stop for repair]
    B -->|Yes| D{Work remaining?}
    D -->|No| E[Report completion]
    D -->|Yes| F[Pick one ready feature and propose a patch]
    F --> G{All cases pass?}
    G -->|Yes| H[Commit accepted patch]
    G -->|No| I[Commit rejection and case feedback]
```

A feature becomes ready when all its prerequisites have passed. Higher priority wins, with ascending ID breaking ties. The generator can only suggest named transformations for the selected feature or previously accepted routes. A separate evaluator runs the fixed input and output pairs through the actual text operations. Rejected patches stay in the audit history and never contribute to the next baseline.

An exception before commit rolls back the draft. The once-only guarantee covers local accepted revisions. External actions would need their own idempotency strategy. The demo generator has recipes for the three bundled features. Add a recipe alongside any new manifest entry or pass a custom generator to `step`.

## Code map

| File | Responsibility |
| --- | --- |
| `harness/__init__.py` | Defines the package. |
| `harness/plan.json` | Supplies priorities, prerequisites, and black-box examples. |
| `harness/manifest.py` | Validates shape, unique IDs, dependency references and acyclicity. |
| `harness/store.py` | Freezes the manifest, serializes writers, records decisions and replays accepted revisions. |
| `harness/session.py` | Selects work, executes text operations, grades the candidate and records the result. |
| `harness/__main__.py` | Runs the temporary demo or advances persistent state by one session. |
| `tests/test_session.py` | Checks ordering, recovery, rejection, concurrency, plan integrity and allowed operations. |

## Design references

The [original long-running harness](https://www.anthropic.com/research/effective-harnesses-for-long-running-agents) and its [autonomous coding example](https://github.com/anthropics/%63laude-quickstarts/tree/main/autonomous-coding) motivate incremental delivery. [Application harness design](https://www.anthropic.com/research/harness-design-long-running-apps) motivates independent evaluation. [Managed agent architecture](https://www.anthropic.com/research/managed-agents) motivates separating execution from the durable session history.
