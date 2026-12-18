"""Benchmark the practical use cases against their baselines at several plan sizes.

Usage::

    python -m benchmarks.bench_use_cases [--json] [--runs N] [--seed S]

For every use case and plan size the harness path and the baseline path are
timed with ``time.perf_counter`` over the same number of runs. Fixture work
(catalog generation, validation, manifest writing, database path allocation)
happens before the timed loop. Each timed harness run uses a fresh SQLite file.
Peak Python heap is measured in a separate ``tracemalloc`` run so tracing does
not inflate the timings; SQLite's own C allocations are not traced.

Every run's deterministic outcome is compared with the first run and checked
against the claimed invariants, so a benchmark that silently stopped doing the
work would fail instead of reporting a fast number.
"""
import argparse
import json
import math
import statistics
import sys
import time
import tracemalloc
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.manifest import read_plan

from use_cases import _common, interrupted_delivery, regression_gated_rollout

SCALES = (6, 16, 32)
SWEEP_SEEDS = 20


def _percentile(sorted_values, fraction):
    if len(sorted_values) == 1:
        return sorted_values[0]
    position = (len(sorted_values) - 1) * fraction
    low = math.floor(position)
    high = min(low + 1, len(sorted_values) - 1)
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * (position - low)


def _stats(samples_ms):
    ordered = sorted(samples_ms)
    mean = statistics.fmean(ordered)
    return {
        "runs": len(ordered),
        "mean_ms": round(mean, 4),
        "p50_ms": round(_percentile(ordered, 0.50), 4),
        "p95_ms": round(_percentile(ordered, 0.95), 4),
        "min_ms": round(ordered[0], 4),
        "ops_per_sec": round(1000.0 / mean, 3),
    }


def _peak_kb(func):
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        func()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return round(peak / 1024.0, 2)


def _time(func, runs):
    samples, outcomes = [], []
    for _ in range(runs):
        start = time.perf_counter()
        outcome = func()
        samples.append((time.perf_counter() - start) * 1000.0)
        outcomes.append(outcome)
    return samples, outcomes


def _catalog(size, seed):
    return _common.default_catalog() if size == 6 else _common.synthetic_catalog(size, seed)


def _same(outcomes, keys, label):
    first = {k: outcomes[0][k] for k in keys}
    for other in outcomes[1:]:
        if {k: other[k] for k in keys} != first:
            raise RuntimeError(f"{label}: outcome changed between identical runs")
    return first


def _bench_rollout_scale(size, runs, seed, scratch):
    catalog = _common.validate_catalog(_catalog(size, seed))
    cfg = regression_gated_rollout._settings(seed, 0.3, 0.35, 40 * size)
    manifest = _common.write_manifest(catalog, scratch / f"rollout-{size}.json")
    plan = read_plan(manifest)
    paths = iter([scratch / f"rollout-{size}-{i}.db" for i in range(runs + 1)])

    def harness():
        return regression_gated_rollout.run_harness(catalog, manifest, next(paths), cfg)

    def baseline():
        return regression_gated_rollout.run_baseline(catalog, plan, cfg)

    h_samples, h_out = _time(harness, runs)
    b_samples, b_out = _time(baseline, runs)
    keys_h = ("confirmed_complete", "delivery_sessions", "rejections", "regressions_blocked",
              "shipped_failing_cases", "accepted_order")
    keys_b = ("reported_complete", "delivery_sessions", "shipped_failing_cases",
              "shipped_broken_features", "accepted_order")
    h, b = _same(h_out, keys_h, f"rollout harness n={size}"), _same(
        b_out, keys_b, f"rollout baseline n={size}")
    if not h["confirmed_complete"] or h["shipped_failing_cases"] != 0:
        raise RuntimeError(f"rollout harness n={size} shipped a regression or did not finish")
    if sorted(h["accepted_order"]) != sorted(plan):
        raise RuntimeError(f"rollout harness n={size} did not accept every feature once")
    h_stats, b_stats = _stats(h_samples), _stats(b_samples)
    h_stats["peak_memory_kb"] = _peak_kb(harness)
    b_stats["peak_memory_kb"] = _peak_kb(baseline)
    # The harness makes one extra ``step`` call that confirms completion.
    h_stats["ms_per_session"] = round(h_stats["mean_ms"] / (h["delivery_sessions"] + 1), 4)
    b_stats["ms_per_session"] = round(b_stats["mean_ms"] / max(1, b["delivery_sessions"]), 4)
    return {
        "features": size,
        "harness": h_stats,
        "baseline": b_stats,
        "quality": {
            "harness_delivery_sessions": h["delivery_sessions"],
            "harness_rejections": h["rejections"],
            "harness_regressions_blocked": h["regressions_blocked"],
            "harness_shipped_failing_cases": h["shipped_failing_cases"],
            "baseline_delivery_sessions": b["delivery_sessions"],
            "baseline_shipped_broken_features": len(b["shipped_broken_features"]),
            "baseline_shipped_failing_cases": b["shipped_failing_cases"],
        },
    }


def _rollout_sweep(seed, scratch):
    catalog = _common.default_catalog()
    manifest = _common.write_manifest(catalog, scratch / "sweep.json")
    plan = read_plan(manifest)
    shipped_runs, harness_runs, harness_failures, extra = 0, 0, 0, []
    for offset in range(SWEEP_SEEDS):
        cfg = regression_gated_rollout._settings(seed + offset, 0.3, 0.35, 240)
        h = regression_gated_rollout.run_harness(catalog, manifest,
                                                 scratch / f"sweep-{offset}.db", cfg)
        b = regression_gated_rollout.run_baseline(catalog, plan, cfg)
        harness_failures += h["shipped_failing_cases"]
        harness_runs += bool(h["shipped_failing_cases"]) or not h["confirmed_complete"]
        shipped_runs += bool(b["shipped_failing_cases"])
        extra.append(h["delivery_sessions"] - b["delivery_sessions"])
    return {"seeds": SWEEP_SEEDS, "harness_runs_with_regressions": harness_runs,
            "harness_failing_cases_total": harness_failures,
            "baseline_runs_with_regressions": shipped_runs,
            "mean_extra_sessions_for_gate": round(statistics.fmean(extra), 3)}


def _bench_resume_scale(size, runs, seed, scratch):
    catalog = _common.validate_catalog(_catalog(size, seed))
    cfg = interrupted_delivery._settings(seed, 0.3, 0.1, 0.2, 0.3, 20 * size, True)
    manifest = _common.write_manifest(catalog, scratch / f"resume-{size}.json")
    tampered = _common.write_manifest(interrupted_delivery._tampered(catalog),
                                      scratch / f"resume-{size}-edited.json")
    plan = read_plan(manifest)
    paths = iter([scratch / f"resume-{size}-{i}.db" for i in range(runs + 1)])

    def harness():
        return interrupted_delivery.run_harness(catalog, manifest, tampered, next(paths), cfg)

    def baseline():
        return interrupted_delivery.run_baseline(catalog, plan, cfg)

    h_samples, h_out = _time(harness, runs)
    b_samples, b_out = _time(baseline, runs)
    h = _same(h_out, ("confirmed_complete", "sessions_started", "crashes", "audit",
                      "idempotent_after_complete", "accepted_order", "shipped_broken_features"),
              f"resume harness n={size}")
    b = _same(b_out, ("completed", "sessions_started", "leaked_drafts", "accepted_features",
                      "rejections_on_corrupted_baseline"), f"resume baseline n={size}")
    audit = h["audit"]
    if (not h["confirmed_complete"] or audit["orphan_proposals"] or h["shipped_broken_features"]
            or set(audit["accepts_per_feature"].values()) != {1}
            or not h["idempotent_after_complete"]):
        raise RuntimeError(f"resume harness n={size} violated once-only recovery")
    h_stats, b_stats = _stats(h_samples), _stats(b_samples)
    h_stats["peak_memory_kb"] = _peak_kb(harness)
    b_stats["peak_memory_kb"] = _peak_kb(baseline)
    h_stats["ms_per_session"] = round(h_stats["mean_ms"] / max(1, h["sessions_started"]), 4)
    b_stats["ms_per_session"] = round(b_stats["mean_ms"] / max(1, b["sessions_started"]), 4)
    return {
        "features": size,
        "harness": h_stats,
        "baseline": b_stats,
        "quality": {
            "harness_sessions_started": h["sessions_started"],
            "harness_crashes": sum(h["crashes"].values()),
            "harness_discarded_drafts": h["crashes"]["after_proposal"],
            "harness_orphan_proposals": audit["orphan_proposals"],
            "harness_accepted_features": audit["accepted"],
            "baseline_completed": b["completed"],
            "baseline_sessions_started": b["sessions_started"],
            "baseline_leaked_drafts": b["leaked_drafts"],
            "baseline_accepted_features": b["accepted_features"],
            "baseline_rejections_on_corrupted_baseline": b["rejections_on_corrupted_baseline"],
        },
    }


def _entry(slug, scales, extra_quality):
    head = scales[0]["harness"]
    quality = {f"n{s['features']}": s["quality"] for s in scales}
    quality.update(extra_quality)
    return {
        "slug": slug,
        "runs": head["runs"],
        "mean_ms": head["mean_ms"],
        "p50_ms": head["p50_ms"],
        "p95_ms": head["p95_ms"],
        "ops_per_sec": head["ops_per_sec"],
        "peak_memory_kb": head["peak_memory_kb"],
        "workload": f"harness on the {scales[0]['features']}-feature plan; "
                    "see scales for baseline and larger plans",
        "scales": scales,
        "quality_metrics": quality,
    }


def run_benchmarks(runs=5, seed=None):
    """Run all workloads. ``seed=None`` uses each use case's default seed."""
    _common.check_int("runs", runs, 1, 1000)
    if seed is not None:
        _common.check_int("seed", seed, -(2 ** 62), 2 ** 62)
    rollout_seed = regression_gated_rollout.DEFAULTS["seed"] if seed is None else seed
    resume_seed = interrupted_delivery.DEFAULTS["seed"] if seed is None else seed
    started = time.perf_counter()
    with TemporaryDirectory(prefix="bench-") as tmp:
        scratch = Path(tmp)
        rollout = [_bench_rollout_scale(n, runs, rollout_seed, scratch) for n in SCALES]
        sweep = _rollout_sweep(rollout_seed, scratch)
        resume = [_bench_resume_scale(n, runs, resume_seed, scratch) for n in SCALES]
    return {
        "benchmarks": [
            _entry(regression_gated_rollout.SLUG, rollout, {"seed_sweep_n6": sweep}),
            _entry(interrupted_delivery.SLUG, resume, {}),
        ],
        "environment": {"python": sys.version.split()[0], "platform": sys.platform,
                        "runs": runs, "seeds": {regression_gated_rollout.SLUG: rollout_seed,
                                               interrupted_delivery.SLUG: resume_seed},
                        "scales": list(SCALES)},
        "total_seconds": round(time.perf_counter() - started, 3),
    }


def _table(report):
    lines = [f"{'use case':<26}{'n':>4}{'path':>10}{'mean ms':>11}{'p95 ms':>11}"
             f"{'ms/sess':>10}{'peak KiB':>11}"]
    for bench in report["benchmarks"]:
        for scale in bench["scales"]:
            for path in ("harness", "baseline"):
                s = scale[path]
                per = s.get("ms_per_session", "")
                lines.append(f"{bench['slug']:<26}{scale['features']:>4}{path:>10}"
                             f"{s['mean_ms']:>11.3f}{s['p95_ms']:>11.3f}{str(per):>10}"
                             f"{s['peak_memory_kb']:>11.1f}")
        lines.append(json.dumps(bench["quality_metrics"], sort_keys=True, ensure_ascii=True))
    lines.append(f"total {report['total_seconds']} s")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m benchmarks.bench_use_cases")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    parser.add_argument("--runs", type=int, default=5, help="timed runs per path and scale")
    parser.add_argument("--seed", type=int, default=None,
                        help="seed for proposals, crashes and synthetic plans "
                             "(default: each use case's own default seed)")
    args = parser.parse_args(argv)
    if not 1 <= args.runs <= 1000:
        parser.error("--runs must be between 1 and 1000")
    if args.seed is not None and not -(2 ** 62) <= args.seed <= 2 ** 62:
        parser.error("--seed must be between -2^62 and 2^62")
    report = run_benchmarks(runs=args.runs, seed=args.seed)
    if args.json:
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=True) + "\n")
    else:
        sys.stdout.write(_table(report) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
