"""Practical, fully offline scenarios built on the resumable feature harness.

Each module exposes ``SLUG``, ``TITLE``, ``SUMMARY`` and ``run(...)``, which
returns a JSON-safe dict with ``slug``, ``title``, ``summary``, ``metrics`` and
``result``. ``run_all`` executes every scenario with its default settings.
"""
from . import interrupted_delivery, regression_gated_rollout

USE_CASES = (regression_gated_rollout, interrupted_delivery)


def run_all(seed=None):
    """Run every use case. ``seed`` overrides each module's default seed."""
    results = []
    for module in USE_CASES:
        results.append(module.run() if seed is None else module.run(seed=seed))
    return {"use_cases": results}


__all__ = ["USE_CASES", "run_all", "interrupted_delivery", "regression_gated_rollout"]
