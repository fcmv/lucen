"""Shared measurement machinery for the benchmark scripts.

A benchmark that can quietly measure the wrong copy of Lucen, or a machine that
has thermally throttled halfway through the run, is worse than no benchmark: it
hands back a number that looks like justification. Everything here exists to
make those failures loud rather than silent.

Three rules the scripts inherit by using this module:

* the working tree is what gets measured, or the run refuses to start;
* the machine is timed before and after, and a run whose speed moved under it
  is reported as unusable rather than quietly averaged;
* a regime is named. `cold` means every rep is the first execution in a fresh
  program; `steady` means the block has settled. An adaptive gate answers
  differently in the two, and a script that does not say which one it measured
  is not evidence of anything.
"""

from __future__ import annotations

import statistics
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]

COLD = "cold"
STEADY = "steady"

# a run whose machine speed moved by more than this is not comparable with
# itself, let alone with a baseline
CANARY_DRIFT_LIMIT = 0.15
# a workload whose slowest timed rep is this much worse than its fastest is too
# noisy to draw a routing conclusion from
SPREAD_LIMIT = 2.5
# The routing rule is that the gate picks a materially faster backend, not that
# it wins coin flips. Two backends within this of each other are the same answer
# on this machine, and calling one of them wrong would be reading noise.
MATCH_MARGIN = 1.10


def require_repo_lucen() -> Path:
    """Refuse to run against an installed copy of Lucen.

    The scripts live two directories below the repo root and are run from their
    own directory, so an installed distribution shadows the working tree unless
    PYTHONPATH says otherwise. Measuring the wrong code is the one failure that
    produces a confident, wrong, green result.
    """
    import lucen

    got = Path(lucen.__file__).resolve().parent
    want = (REPO_ROOT / "lucen").resolve()
    if got != want:
        raise SystemExit(
            f"refusing to run: lucen imports from\n  {got}\n"
            f"but the working tree is\n  {want}\n\n"
            f"run with PYTHONPATH={REPO_ROOT}"
        )
    return got


def canary(reps: int = 3) -> float:
    """Seconds for a fixed pure-Python loop: how fast this machine is right now.

    Deliberately not a Lucen path. It is the yardstick the run is measured
    against, so it has to be immune to whatever the run is changing.
    """
    best = None
    for _ in range(reps):
        xs = list(range(200_000))
        ys = [0] * 200_000
        t0 = time.perf_counter()
        for i in range(len(xs)):
            ys[i] = xs[i] * 2 + 1
        elapsed = time.perf_counter() - t0
        best = elapsed if best is None else min(best, elapsed)
    assert best is not None
    return best


@dataclass
class Sample:
    """One workload measured under one backend in one regime."""

    times: List[float] = field(default_factory=list)
    backends: List[str] = field(default_factory=list)

    @property
    def median(self) -> float:
        return statistics.median(self.times)

    @property
    def fastest(self) -> float:
        return min(self.times)

    @property
    def spread(self) -> float:
        """Slowest timed rep over fastest. 1.0 is a perfectly quiet machine."""
        return max(self.times) / min(self.times) if min(self.times) > 0 else float("inf")

    @property
    def settled_backend(self) -> str:
        """What the block ended up on, which for an adaptive gate is the answer."""
        return self.backends[-1] if self.backends else "?"

    @property
    def stable(self) -> bool:
        """Whether the backend held for every timed rep.

        A block that crosses over mid-measurement is not a wrong answer; it is a
        different question, and the caller should be told rather than handed a
        median across two regimes.
        """
        return len(set(self.backends)) <= 1

    @property
    def noisy(self) -> bool:
        return self.spread > SPREAD_LIMIT


def _reset(cold: bool) -> None:
    from lucen.execution import dispatch, process_backend

    dispatch.reset_runtime_state()
    if cold:
        dispatch.shutdown()
        process_backend.shutdown()
        if hasattr(process_backend, "_warmup_ns"):
            process_backend._warmup_ns = None
        process_backend._spawn_safety.clear()


class _RuntimeState:
    """Each alternative owns its adaptive history and its pools."""

    def __init__(self) -> None:
        from lucen.execution import dispatch, process_backend

        self.dispatch = {
            name: None if name == "_pool" else {}
            for name in ("_pool", "_memo", "_scaling", "_probes", "_collected", "_stats")
            if hasattr(dispatch, name)
        }
        self.process = {
            name: {} if name == "_spawn_safety" else None
            for name in ("_pool", "_warmup_ns", "_spawn_safety")
            if hasattr(process_backend, name)
        }

    @contextmanager
    def activate(self) -> Iterator[None]:
        from lucen.execution import dispatch, process_backend

        saved = []
        for module, state in ((dispatch, self.dispatch), (process_backend, self.process)):
            saved.append((module, state, {name: getattr(module, name) for name in state}))
            for name, value in state.items():
                setattr(module, name, value)
        try:
            yield
        finally:
            for module, state, previous in saved:
                for name in state:
                    state[name] = getattr(module, name)
                    setattr(module, name, previous[name])

    def close(self) -> None:
        with self.activate():
            shutdown()


def measure(
    run: Callable[[], str],
    *,
    regime: str,
    reps: int = 11,
    warmup: int = 4,
    cool_s: float = 2.0,
) -> Sample:
    """Time `run`, which performs one execution and returns the backend used.

    `cold` resets before every rep, so each one is the first execution in a
    fresh program: costs a process pays once (the calibration probe, building
    the process pool) land in every rep, which is the right price for a script
    that runs its block once.

    `steady` resets once, spends the warm-up reps letting the gate settle, and
    then times. Costs paid once per process land in the warm-up, which is the
    right price for a block inside a long-running program.
    """
    return measure_interleaved(
        {"run": run}, regime=regime, reps=reps, warmup=warmup, cool_s=cool_s, gap_s=0.0
    )["run"]


def measure_interleaved(
    runs: Dict[str, Callable[[], str]],
    *,
    regime: str,
    reps: int = 11,
    warmup: int = 4,
    cool_s: float = 2.0,
    gap_s: float = 0.1,
) -> Dict[str, Sample]:
    """Time several alternatives against each other, one rep of each in turn.

    Measuring every rep of A and then every rep of B compares A's conditions
    against B's. On a machine whose clock moves under it - thermal throttling,
    a boost ramp after the cooldown - that difference lands entirely inside the
    comparison, and the alternative measured while the machine was fastest
    wins. Interleaving puts them under the same conditions rep by rep.

    Compare these on `Sample.fastest` rather than `median`: the fastest sample
    is the one taken when the machine interfered least, and it is the only
    statistic here that a drifting clock cannot inflate.
    """
    if regime not in (COLD, STEADY):
        raise ValueError(f"unknown regime {regime!r}")
    time.sleep(cool_s)
    samples = {label: Sample() for label in runs}
    states = {label: _RuntimeState() for label in runs}
    try:
        if regime == STEADY:
            for _ in range(warmup):
                for label, run in runs.items():
                    with states[label].activate():
                        run()
        for _ in range(reps):
            for label, run in runs.items():
                with states[label].activate():
                    if regime == COLD:
                        _reset(cold=True)
                    time.sleep(gap_s)
                    t0 = time.perf_counter()
                    backend = run()
                    samples[label].times.append(time.perf_counter() - t0)
                    samples[label].backends.append(backend)
    finally:
        for state in states.values():
            state.close()
    return samples


@contextmanager
def machinery_only() -> Iterator[None]:
    """Run with the profitability gate disabled.

    A forced backend is otherwise still only a request: the gate can decline it
    and run sequentially, and the row then reports sequential's time under the
    forced backend's name. Timing a backend means timing the backend.
    """
    from lucen.execution import dispatch
    from lucen.support import costmodel

    real_profitable = dispatch._profitable
    real_static = costmodel.statically_unprofitable
    dispatch._profitable = lambda *a, **k: True
    costmodel.statically_unprofitable = lambda *a, **k: False
    try:
        yield
    finally:
        dispatch._profitable = real_profitable
        costmodel.statically_unprofitable = real_static


def backend_used() -> str:
    from lucen.execution import dispatch

    stats = list(dispatch.get_block_stats().values())
    return stats[-1]["backend"] if stats else "?"


def environment() -> Dict[str, object]:
    from lucen.execution import _accel

    gil = getattr(sys, "_is_gil_enabled", lambda: True)()
    import os

    return {
        "python": sys.version.split()[0],
        "gil": bool(gil),
        "native_accel": bool(_accel.ACCELERATED),
        "cores": os.cpu_count(),
        "platform": sys.platform,
    }


def describe(env: Dict[str, object], canary_s: float) -> str:
    build = "free-threaded" if not env["gil"] else "GIL"
    accel = "native" if env["native_accel"] else "pure-python"
    return (
        f"python {env['python']} ({build}, {accel})  cores={env['cores']}  "
        f"{env['platform']}  canary={canary_s * 1000:.1f}ms"
    )


def drift_verdict(before: float, after: float) -> Optional[str]:
    """A complaint about the machine, or None if the run is comparable."""
    drift = abs(after - before) / before
    if drift <= CANARY_DRIFT_LIMIT:
        return None
    direction = "slower" if after > before else "faster"
    return (
        f"machine drifted {drift * 100:.0f}% {direction} during the run "
        f"({before * 1000:.1f}ms -> {after * 1000:.1f}ms). Absolute timings are "
        f"not comparable; re-run on an idle machine before drawing a conclusion."
    )


def shutdown() -> None:
    from lucen.execution import dispatch, process_backend

    dispatch.shutdown()
    process_backend.shutdown()


# --- correctness -------------------------------------------------------------


def _norm(value):
    import array

    if isinstance(value, array.array):
        return list(value)
    if isinstance(value, (bytearray, memoryview)):
        return list(bytes(value))
    if isinstance(value, (list, tuple)):
        return [_norm(v) for v in value]
    return value


def data_keys(env: Dict[str, object]) -> Sequence[str]:
    import types

    return sorted(
        k
        for k, v in env.items()
        if not callable(v) and not isinstance(v, types.ModuleType) and not k.startswith("__")
    )


def golden(src: str, factory: Callable[[int], dict], n: int) -> dict:
    env = factory(n)
    exec(src, env)
    return env


def bit_identical(env: dict, gold: dict, keys: Sequence[str]) -> bool:
    return all(_norm(env[k]) == _norm(gold[k]) for k in keys)
