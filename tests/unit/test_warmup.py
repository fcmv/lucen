"""The process pool's build cost, and where the gate charges it (spec 5.17).

Standing a pool up costs an interpreter start and a re-import in every worker,
which the gate used to treat as free. These cover the seed, the measurement
that replaces it, and the amortisation that stops the charge from becoming
self-fulfilling.
"""

from __future__ import annotations

import ast
import copy

import pytest

from lucen.analysis.rewriter import analyze_source
from lucen.analysis.scanner import scan_source
from lucen.analysis.selector import select
from lucen.codegen import generate
from lucen.execution import dispatch, process_backend
from lucen.execution.dispatch import execute, make_spec
from lucen.support import config, costmodel
from lucen.support.errors import (
    ErrorsMode,
    clear_fallback_report,
    get_fallback_report,
    set_errors_mode,
)


@pytest.fixture
def _free_pool_warmup(monkeypatch):
    monkeypatch.setattr(process_backend, "_warmup_ns", None)
    monkeypatch.setattr(process_backend.os, "cpu_count", lambda: 8)


@pytest.fixture(autouse=True)
def _clean_state():
    set_errors_mode(ErrorsMode.REPORT)
    clear_fallback_report()
    dispatch.reset_runtime_state()
    config.set_active(config.Config())
    yield
    clear_fallback_report()
    dispatch.reset_runtime_state()
    config.set_active(config.Config())


def build(src: str):
    scan = scan_source(src, "t.py")
    analysis = analyze_source(src, scan, "t.py")[0]
    decision = select(analysis, workers=8)
    artifact = generate(analysis, decision, "t.py")
    assert artifact is not None
    return analysis, make_spec(analysis, decision, artifact)


def dense_map():
    return build("# LUCEN START\nfor i in range(len(xs)):\n    ys[i] = big(xs[i])\n# LUCEN END\n")


# --- the seed ----------------------------------------------------------------


def test_spawn_is_seeded_far_above_fork():
    assert costmodel.warmup_seed_ns(8, spawn=True) > 20 * costmodel.warmup_seed_ns(8, spawn=False)


@pytest.mark.parametrize("spawn", [True, False])
def test_the_seed_grows_with_the_worker_count(spawn):
    seeds = [costmodel.warmup_seed_ns(w, spawn) for w in (1, 2, 4, 8, 16)]
    assert seeds == sorted(seeds)
    assert seeds[0] < seeds[-1]


def test_the_seed_is_under_the_measured_cost():
    # Deliberate: the one dispatch that has to use the seed cannot have measured
    # anything yet, and a seed set too high declines a block that would have won.
    # ~470ms measured for 12 workers on a spawn platform with a light import graph.
    assert costmodel.warmup_seed_ns(12, spawn=True) < 470_000_000


# --- what the gate charges ---------------------------------------------------


def test_a_thread_dispatch_is_never_charged_for_a_process_pool():
    assert dispatch._warmup_charge("thread", 8, 0) == 0.0
    assert dispatch._warmup_charge("sequential", 8, 0) == 0.0


def test_a_standing_pool_is_free(monkeypatch):
    monkeypatch.setattr(process_backend, "pool_is_up", lambda: True)
    monkeypatch.setattr(process_backend, "warmup_ns", lambda w: 500_000_000.0)
    assert dispatch._warmup_charge("process", 8, 0) == 0.0


def test_a_cold_pool_is_charged(monkeypatch):
    monkeypatch.setattr(process_backend, "pool_is_up", lambda: False)
    monkeypatch.setattr(process_backend, "warmup_ns", lambda w: 500_000_000.0)
    assert dispatch._warmup_charge("process", 8, 0) == 500_000_000.0


def test_the_charge_is_amortised_over_the_runs_seen(monkeypatch):
    # The pool outlives the execution that builds it. Charging one execution the
    # whole cost declines the block, so the pool is never built, so the next
    # execution is charged again - a block that would repay the pool in three
    # runs would never reach the third.
    monkeypatch.setattr(process_backend, "pool_is_up", lambda: False)
    monkeypatch.setattr(process_backend, "warmup_ns", lambda w: 600_000_000.0)
    charges = [dispatch._warmup_charge("process", 8, prior) for prior in range(4)]
    assert charges == [600_000_000.0, 300_000_000.0, 200_000_000.0, 150_000_000.0]


def test_prior_runs_counts_completed_executions():
    _, spec = dense_map()
    assert dispatch._prior_runs(spec) == 0
    dispatch._stats[spec.key] = dispatch._zero_stats(runs=3)
    assert dispatch._prior_runs(spec) == 3


# --- the measurement ---------------------------------------------------------


@pytest.mark.parametrize("stop", ["shutdown", "_recycle"])
def test_matching_startup_sample_expires_after_pool_stop(monkeypatch, stop):
    from concurrent.futures import Future
    from types import SimpleNamespace

    class Pool:
        def __init__(self, max_workers):
            assert max_workers == 8

        def submit(self, *args):
            future = Future()
            future.set_result(None)
            return future

        def shutdown(self, **kwargs):
            assert kwargs["wait"] == (stop == "shutdown")

    now = 10
    ticks = iter([0, 133_000_000])
    clock = SimpleNamespace(
        monotonic_ns=lambda: now, perf_counter_ns=lambda: next(ticks), sleep=lambda _: None
    )
    monkeypatch.setattr(process_backend, "time", clock)
    monkeypatch.setattr(process_backend, "_pool", None)
    monkeypatch.setattr(process_backend, "ProcessPoolExecutor", Pool)
    monkeypatch.setattr(process_backend, "_start_method", lambda: "spawn")
    process_backend._ensure_pool(16)
    getattr(process_backend, stop)()
    now += process_backend._STARTUP_TTL_NS - 1
    assert process_backend.warmup_ns(8) == 123_000_000.0
    assert process_backend.warmup_ns(4) == costmodel.warmup_seed_ns(4, spawn=True)
    monkeypatch.setattr(process_backend, "_start_method", lambda: "fork")
    assert process_backend.warmup_ns(8) == costmodel.warmup_seed_ns(8, spawn=False)
    monkeypatch.setattr(process_backend, "_start_method", lambda: "spawn")
    now += 1
    assert process_backend.warmup_ns(8) == costmodel.warmup_seed_ns(8, spawn=True)


def test_failed_ping_does_not_supply_a_startup_sample(monkeypatch):
    from concurrent.futures import Future
    from types import SimpleNamespace

    failed = Future()
    failed.set_exception(RuntimeError("worker failed"))
    pool = SimpleNamespace(submit=lambda *args: failed)
    monkeypatch.setattr(process_backend, "_pool", None)
    monkeypatch.setattr(process_backend, "ProcessPoolExecutor", lambda **kwargs: pool)
    monkeypatch.setattr(
        process_backend, "_warmup_ns", process_backend._StartupSample(2, "spawn", 1, 5)
    )
    process_backend._ensure_pool(2)
    assert process_backend._warmup_ns is None


def test_an_unbuilt_pool_falls_back_to_the_seed(monkeypatch):
    monkeypatch.setattr(process_backend, "_warmup_ns", None)
    monkeypatch.setattr(process_backend, "_start_method", lambda: "spawn")
    assert process_backend.warmup_ns(4) == costmodel.warmup_seed_ns(4, spawn=True)


def test_the_start_method_decides_which_seed(monkeypatch):
    monkeypatch.setattr(process_backend, "_warmup_ns", None)
    monkeypatch.setattr(process_backend, "_start_method", lambda: "fork")
    assert process_backend.warmup_ns(4) == costmodel.warmup_seed_ns(4, spawn=False)


# --- end to end --------------------------------------------------------------


def test_a_block_that_cannot_repay_the_pool_runs_sequentially(monkeypatch):
    monkeypatch.setattr(dispatch, "free_threaded", lambda: False)
    monkeypatch.setattr(process_backend, "pool_is_up", lambda: False)
    monkeypatch.setattr(process_backend, "warmup_ns", lambda w: 100_000_000.0)
    analysis, spec = dense_map()
    n = 2000
    dispatch._memo[spec.key] = (20_000.0, n, 0)
    env = {"xs": list(range(n)), "ys": [0] * n, "big": lambda v: v * 2 + 1}
    iterable = eval(ast.unparse(analysis.for_node.iter), dict(env))
    got = copy.deepcopy(env)
    execute(spec, iterable, got)

    assert got["ys"] == [v * 2 + 1 for v in range(n)]
    assert dispatch.get_block_stats()[spec.key]["backend"] == "sequential"
    reasons = [r.message for r in get_fallback_report() if r.error == "PARALLEL_UNPROFITABLE"]
    assert reasons and "start the process pool" in reasons[0]


def test_the_same_block_is_profitable_once_the_charge_is_amortised():
    # Same numbers as the test above, four executions in: the block clears the
    # bar it could not clear when it was carrying the whole pool on its own.
    _, spec = dense_map()
    n, t_ns = 2000, 20_000.0
    assert not dispatch._profitable(spec, t_ns, n, 8, 16, "process", None, 100_000_000.0)
    assert dispatch._profitable(spec, t_ns, n, 8, 16, "process", None, 100_000_000.0 / 4)


def test_a_warm_pool_leaves_the_decision_where_it_was():
    _, spec = dense_map()
    assert dispatch._profitable(spec, 20_000.0, 2000, 8, 16, "process", None, 0.0)
