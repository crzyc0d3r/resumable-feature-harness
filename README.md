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

![The harness replays accepted changes before proposing one ready feature and recording the results of the full suite.](docs/architecture.svg)

A feature becomes ready when all its prerequisites have passed. Higher priority wins, with ascending ID breaking ties. The generator can only suggest named transformations for the selected feature or previously accepted routes. A separate evaluator runs the fixed input and output pairs through the actual text operations. Rejected patches stay in the audit history and never contribute to the next baseline.

An exception before commit rolls back the draft. The once-only guarantee covers local accepted revisions. External actions would need their own idempotency strategy. The demo generator has recipes for the three bundled features. Add a recipe alongside any new manifest entry or pass a custom generator to `step`.

## Practical Use Cases

Two offline scenarios in `use_cases/` exercise `harness.manifest.read_plan`, `harness.session.step`, `harness.session.evaluate`, and `harness.store.replay` on a six-feature customer-record normalization plan (`strip_padding`, `email_key`, `country_code`, `city_key`, `display_name`, and `sku_code`):

1. **Regression-gated rollout (`use_cases/regression_gated_rollout.py`)**: A seeded fallible proposer suggests one feature change per session and occasionally emits a wrong recipe or a collateral refactor touching an earlier route. The harness gates every acceptance on the full accepted suite (`harness.session.step`), while a symmetric self-graded baseline checks only the candidate feature's own examples. With the default seed (`7`), the harness blocks 2 collateral regressions across 8 delivery sessions and ships 0 broken features; the self-graded baseline reports completion in 6 sessions with 2 broken features (4 failing cases).
2. **Interrupted delivery recovery (`use_cases/interrupted_delivery.py`)**: The same six-feature rollout runs under deterministic generator crashes and post-proposal crashes, plus a mid-run attempt to alter expected outputs in the manifest. The harness rolls back every uncommitted draft inside SQLite (`harness.store.journal`), accepts each feature once with 0 orphan proposals, confirms idempotent completion, and refuses the tampered manifest. A symmetric in-place checkpoint baseline applies drafts before grading, leaks uncommitted edits across crashes, and stalls at 4 of 6 features after exhausting its 120-session budget.

Run both scenarios locally (no network or API keys required):

```sh
python -B -m use_cases
python -B -m use_cases --json
python -B -m use_cases --seed 5
```

## Benchmarks

Run the offline benchmark suite across 6-, 16-, and 32-feature acyclic plans (each timed with `time.perf_counter()`, with peak Python heap measured separately via `tracemalloc` and fixture setup excluded from timed loops):

```sh
python -B -m benchmarks.bench_use_cases
python -B -m benchmarks.bench_use_cases --json --runs 5
```

Measured locally on Windows (`win32`), Python 3.13.9, 5 timed runs per path and scale, default seeds (`7` for `regression_gated_rollout`, `11` for `interrupted_delivery`):

| Use case | Features | Path | Mean (ms) | p50 (ms) | p95 (ms) | Ops/s | Peak heap (KiB) | Quality outcome |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| `regression_gated_rollout` | 6 | harness | 42.62 | 42.17 | 43.45 | 23.5 | 25.7 | 8 sessions, 2 regressions blocked, 0 broken shipped |
| `regression_gated_rollout` | 6 | baseline | 0.12 | 0.10 | 0.18 | 8249.5 | 5.3 | 6 sessions, 2 broken features (4 failing cases) |
| `regression_gated_rollout` | 16 | harness | 160.80 | 161.12 | 170.41 | 6.2 | 39.8 | 30 sessions, 9 regressions blocked, 0 broken shipped |
| `regression_gated_rollout` | 16 | baseline | 0.41 | 0.36 | 0.57 | 2431.2 | 7.2 | 21 sessions, 4 broken features (8 failing cases) |
| `regression_gated_rollout` | 32 | harness | 470.35 | 476.65 | 481.96 | 2.1 | 83.9 | 81 sessions, 33 regressions blocked, 0 broken shipped |
| `regression_gated_rollout` | 32 | baseline | 0.78 | 0.79 | 0.83 | 1287.8 | 11.5 | 41 sessions, 10 broken features (18 failing cases) |
| `interrupted_delivery` | 6 | harness | 69.18 | 69.06 | 77.56 | 14.5 | 31.8 | 18 sessions, 9 crashes, 0 orphans, 6/6 accepted |
| `interrupted_delivery` | 6 | baseline | 1.99 | 1.97 | 2.04 | 502.0 | 7.8 | 120 sessions, 44 leaked drafts, stalled at 4/6 |
| `interrupted_delivery` | 16 | harness | 209.58 | 207.51 | 224.93 | 4.8 | 68.1 | 53 sessions, 24 crashes, 0 orphans, 16/16 accepted |
| `interrupted_delivery` | 16 | baseline | 5.84 | 5.81 | 5.97 | 171.3 | 9.1 | 320 sessions, 103 leaked drafts, stalled at 11/16 |
| `interrupted_delivery` | 32 | harness | 444.57 | 443.83 | 457.95 | 2.2 | 126.6 | 96 sessions, 41 crashes, 0 orphans, 32/32 accepted |
| `interrupted_delivery` | 32 | baseline | 12.48 | 11.94 | 14.12 | 80.1 | 7.9 | 640 sessions, 173 leaked drafts, stalled at 2/32 |

Across a 20-seed sweep on the 6-feature rollout (`seed_sweep_n6`), the harness shipped 0 regressions across all 20 seeds at an average cost of 2.35 extra sessions, while the self-graded baseline shipped broken features on 16 of 20 seeds. Wall-clock timings depend on local disk latency because every harness session commits a durable SQLite transaction (~4–6 ms per session locally, versus ~0.02 ms per session for the non-durable in-memory baselines); deterministic quality metrics and acceptance orders are invariant across runs and `PYTHONHASHSEED`.

## Code map

| File | Responsibility |
| --- | --- |
| `harness/__init__.py` | Defines the package. |
| `harness/plan.json` | Supplies priorities, prerequisites, and black-box examples. |
| `harness/manifest.py` | Validates shape, unique IDs, dependency references and acyclicity. |
| `harness/store.py` | Freezes the manifest, serializes writers, records decisions and replays accepted revisions. |
| `harness/session.py` | Selects work, executes text operations, grades the candidate and records the result. |
| `harness/__main__.py` | Runs the temporary demo or advances persistent state by one session. |
| `use_cases/__init__.py` | Exports the practical use cases and `run_all()`. |
| `use_cases/__main__.py` | CLI runner (`python -m use_cases [--json] [--seed N]`). |
| `use_cases/_common.py` | Shared catalog validation, synthetic plan generator, durable replay helpers, and seeded fallible proposer. |
| `use_cases/regression_gated_rollout.py` | Full-suite regression gating vs. self-graded rollout on customer-record normalizers. |
| `use_cases/interrupted_delivery.py` | Crash-safe transactional resumption and tamper rejection vs. in-place checkpointing. |
| `benchmarks/__init__.py` | Defines the benchmark package. |
| `benchmarks/bench_use_cases.py` | Multi-scale latency, memory, and deterministic quality benchmark harness (`--json`, `--runs`, `--seed`). |
| `tests/test_session.py` | Checks ordering, recovery, rejection, concurrency, plan integrity and allowed operations. |
| `tests/test_use_cases.py` | Verifies validation, use-case invariants, independent text-operation oracle, CLI determinism, and benchmarks. |

## Design references

The [original long-running harness](https://www.anthropic.com/research/effective-harnesses-for-long-running-agents) and its [autonomous coding example](https://github.com/anthropics/%63laude-quickstarts/tree/main/autonomous-coding) motivate incremental delivery. [Application harness design](https://www.anthropic.com/research/harness-design-long-running-apps) motivates independent evaluation. [Managed agent architecture](https://www.anthropic.com/research/managed-agents) motivates separating execution from the durable session history.
