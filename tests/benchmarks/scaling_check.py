"""Validation for measured thread scaling (spec 5.17).

Two shapes the shape-based routing (ADR 0013) cannot judge on its own:

* a dense map whose body spends its time in a C call that releases the GIL,
  which routes to PROCESS on shape and pays a pickled round trip for work that
  threads would do with none;
* a by-reference block that routes to THREAD on shape and whose body never
  leaves the GIL, so the worker count buys nothing.

Both are decided by the same measurement. This script prints the forced
backends for reference, then the gate's choice under the old free-scaling
assumption and under the measured model.
"""

from __future__ import annotations

import hashlib
import statistics
import time

import harness
from bench import _wl, build_spec, iterable_for

from lucen.execution import dispatch
from lucen.execution.dispatch import execute
from lucen.support import config, costmodel

REPS = 7


class Cell:
    __slots__ = ("v",)

    def __init__(self, v: float):
        self.v = v


def digest(block: bytes) -> str:
    return hashlib.sha256(block).hexdigest()


GIL_RELEASING = (
    "gil-releasing map",
    _wl("for i in range(len(xs)):", ["ys[i] = digest(xs[i])"]),
    lambda n: {
        "xs": [bytes((k * 7 + j) % 251 for j in range(64)) * 1024 for k in range(n)],
        "ys": [""] * n,
        "digest": digest,
    },
    4_000,
)

GIL_BOUND = (
    "gil-bound by-reference",
    _wl("for i in range(len(cells)):", ["cells[i].v = cells[i].v * 2.0 + 1.0"]),
    lambda n: {"cells": [Cell(float(k)) for k in range(n)]},
    2_000_000,
)


def _median(spec, analysis, factory, n, backend):
    """Median wall time, and the backend that actually ran.

    A forced backend is still only a request: a shape a process worker cannot
    return runs sequentially instead, and reporting the request rather than the
    run would make sequential look like a process win.
    """
    times, actual = [], "?"
    with harness.machinery_only():
        for _ in range(REPS):
            dispatch.reset_runtime_state()
            env = factory(n)
            t0 = time.perf_counter()
            execute(spec, iterable_for(analysis, env), env, force_backend=backend)
            times.append(time.perf_counter() - t0)
            actual = _backend_of()
    return statistics.median(times), actual


def _backend_of() -> str:
    stats = list(dispatch.get_block_stats().values())
    return stats[-1]["backend"] if stats else "?"


def _legacy(enabled: bool) -> None:
    """Restore the pre-measurement gain term and disable the promotion."""
    if enabled:
        costmodel.scaling_factor = lambda workers, fraction: 1.0 - 1.0 / max(workers, 2)
        costmodel.GIL_THREAD_MIN_FRACTION = 2.0
    else:
        costmodel.scaling_factor = _REAL_SCALING_FACTOR
        costmodel.GIL_THREAD_MIN_FRACTION = _REAL_FLOOR


_REAL_SCALING_FACTOR = costmodel.scaling_factor
_REAL_FLOOR = costmodel.GIL_THREAD_MIN_FRACTION


def _gate_series(spec, analysis, factory, n, runs=4):
    """Backend and wall time for consecutive runs, sharing runtime state.

    The inferred fraction only exists after a dispatch has finished, so a block
    the slice probe cannot re-run changes its mind on the second execution
    rather than the first.
    """
    dispatch.reset_runtime_state()
    out = []
    for _ in range(runs):
        env = factory(n)
        t0 = time.perf_counter()
        execute(spec, iterable_for(analysis, env), env)
        out.append((_backend_of(), time.perf_counter() - t0))
    return out


def _fmt(t: float) -> str:
    return f"{t * 1000:.1f}"


def main() -> int:
    harness.require_repo_lucen()
    config.set_active(config.Config())
    canary_before = harness.canary()
    print(
        f"Measured thread scaling  |  {harness.describe(harness.environment(), canary_before)}  "
        f"|  median of {REPS}\n"
    )

    for name, src, factory, n in (GIL_RELEASING, GIL_BOUND):
        analysis, _, spec = build_spec(src)
        if spec is None:
            print(f"{name}: not parallel-eligible\n")
            continue
        print(f"## {name}  (n={n:,})\n")
        forced = {}
        for backend in ("sequential", "thread", "process"):
            median, actual = _median(spec, analysis, factory, n, backend)
            forced[actual] = min(forced.get(actual, median), median)
        best = min(forced, key=forced.get)
        print(
            "forced:  "
            + "  ".join(f"{b}={_fmt(t)}ms" for b, t in forced.items())
            + f"   -> fastest is {best}\n"
        )

        for label, legacy in (("free-scaling (old)", True), ("measured (new)", False)):
            _legacy(legacy)
            series = _gate_series(spec, analysis, factory, n)
            picks = "  ".join(f"{b}/{_fmt(t)}ms" for b, t in series)
            final = series[-1][0]
            verdict = "matches fastest" if final == best else f"MISSES ({best} was faster)"
            print(f"{label:20} {picks}   -> {verdict}")
        _legacy(False)
        print()

    canary_after = harness.canary()
    harness.shutdown()
    complaint = harness.drift_verdict(canary_before, canary_after)
    if complaint:
        print(f"UNUSABLE RUN: {complaint}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
