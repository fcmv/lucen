"""Measured thread scaling: the gain term, the probe guard, and the promotion.

The model used to assume a body scales with the worker count. These cover the
measurement that replaces the assumption (spec 5.17, ADR 0015): what it is
allowed to measure, what it does with the answer, and that a promoted block is
still bit-identical.
"""

from __future__ import annotations

import ast
import copy
import time
from concurrent.futures import Future

import pytest

from lucen.analysis.rewriter import analyze_source
from lucen.analysis.scanner import scan_source
from lucen.analysis.selector import select
from lucen.codegen import generate
from lucen.execution import dispatch
from lucen.execution.dispatch import execute, make_spec
from lucen.support import config, costmodel
from lucen.support.errors import ErrorsMode, clear_fallback_report, set_errors_mode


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


class Cell:
    __slots__ = ("v",)

    def __init__(self, v: float):
        self.v = v


def block(body_lines, header="for i in range(len(xs)):", clauses=""):
    suffix = f" {clauses}" if clauses else ""
    body = "\n".join("    " + line for line in body_lines)
    return f"# LUCEN START{suffix}\n{header}\n{body}\n# LUCEN END\n"


def build(src: str):
    scan = scan_source(src, "t.py")
    analysis = analyze_source(src, scan, "t.py")[0]
    decision = select(analysis, workers=8)
    artifact = generate(analysis, decision, "t.py")
    assert artifact is not None
    return analysis, make_spec(analysis, decision, artifact)


def run(spec, analysis, env, backend=None):
    env = copy.deepcopy(env)
    iterable = eval(ast.unparse(analysis.for_node.iter), dict(env))
    execute(spec, iterable, env, force_backend=backend)
    return env


def dense_map():
    return build(block(["ys[i] = big(xs[i])"]))


# --- the gain term -----------------------------------------------------------


@pytest.mark.parametrize("workers", [2, 4, 8, 64])
def test_unmeasured_body_keeps_the_free_scaling_assumption(workers):
    assert costmodel.scaling_factor(workers, None) == 1.0 - 1.0 / workers
    assert costmodel.scaling_factor(workers, 1.0) == pytest.approx(1.0 - 1.0 / workers)


@pytest.mark.parametrize("workers", [2, 8, 64])
def test_a_body_that_never_yields_projects_no_gain(workers):
    assert costmodel.scaling_factor(workers, 0.0) == 0.0


def test_scaling_factor_is_monotone_in_the_measured_fraction():
    factors = [costmodel.scaling_factor(8, f / 10.0) for f in range(11)]
    assert factors == sorted(factors)


@pytest.mark.parametrize("workers", [2, 4, 12])
def test_parallel_fraction_inverts_the_amdahl_speedup(workers):
    for fraction in (0.0, 0.25, 0.5, 0.9, 1.0):
        speedup = 1.0 / ((1.0 - fraction) + fraction / workers)
        assert costmodel.parallel_fraction(speedup, workers) == pytest.approx(fraction)


def test_parallel_fraction_clamps_impossible_speedups():
    assert costmodel.parallel_fraction(0.2, 8) == 0.0
    assert costmodel.parallel_fraction(99.0, 8) == pytest.approx(1.0)


def test_a_thread_measurement_does_not_reach_the_process_path():
    # The two backends scale for unrelated reasons, so the store is keyed by
    # backend and a thread measurement is simply not found under "process".
    _, spec = dense_map()
    dispatch._scaling_store(spec, "thread", 0.0, measured=True)
    assert dispatch._scaling_lookup(spec, "thread") == 0.0
    assert dispatch._scaling_lookup(spec, "process") is None


def test_a_process_measurement_is_honoured_once_it_exists():
    # What a process dispatch cannot reach is 1 - 1/W of the serial time when W
    # counts logical processors on a hybrid or SMT part. Measured, it says so.
    _, spec = dense_map()
    assert dispatch._profitable(spec, 50_000.0, 100_000, 12, 24, "process", None)
    assert not dispatch._profitable(spec, 50_000.0, 100_000, 12, 24, "process", 0.0)


@pytest.mark.parametrize("workers", [1, 2, 12])
def test_a_single_worker_pool_removes_nothing(workers):
    # A pool of one runs its chunks one after another. The old floor of
    # max(workers, 2) credited it with removing half the serial time.
    expected = 0.0 if workers == 1 else 1.0 - 1.0 / workers
    assert costmodel.scaling_factor(workers, None) == pytest.approx(expected)
    assert costmodel.parallel_fraction(2.0, 1) == 0.0


# --- what the probe is allowed to re-run -------------------------------------


def test_probe_accepts_a_dense_map():
    _, spec = dense_map()
    assert dispatch._scaling_probe_ok(spec)


@pytest.mark.parametrize(
    "src",
    [
        block(["total += xs[i]"]),
        block(["xs[i] = xs[i] * 2"]),
        block(["ys[i] = big(xs[i])"], clauses="trust=callables"),
        block(["ys[i] = big(xs[i])"], clauses="on_error=collect"),
    ],
    ids=["reduction", "in-place", "trusted", "collects-errors"],
)
def test_probe_refuses_anything_it_cannot_re_run(src):
    _, spec = build(src)
    assert not dispatch._scaling_probe_ok(spec)


@pytest.mark.parametrize("trusted", ["big", "helpers", "helpers.big"])
def test_probe_refuses_config_trusted_helpers(trusted):
    path = "helpers.big" if "." in trusted or trusted == "helpers" else "big"
    _, spec = build(block([f"ys[i] = {path}(xs[i])"]))
    config.set_active(config.Config(trust_callables=frozenset({trusted})))
    assert not dispatch._scaling_probe_ok(spec)


def test_unrelated_config_trust_does_not_disable_the_probe():
    _, spec = dense_map()
    config.set_active(config.Config(trust_callables=frozenset({"other"})))
    assert dispatch._scaling_probe_ok(spec)


def test_config_trust_skips_duplicated_work_during_dispatch(monkeypatch):
    analysis, spec = dense_map()
    n = 8000
    config.set_active(config.Config(trust_callables=frozenset({"big"})))
    dispatch._memo[spec.key] = (50_000.0, n, 0)
    monkeypatch.setattr(dispatch, "_profitable", lambda *args: False)

    def forbidden_probe(*args):
        raise AssertionError("A waived helper must not be re-run")

    monkeypatch.setattr(dispatch, "_measure_fraction", forbidden_probe)
    calls = []

    def big(value):
        calls.append(value)
        return value * 2 + 1

    got = run(spec, analysis, {"xs": list(range(n)), "ys": [0] * n, "big": big})
    assert calls == list(range(n))
    assert got["ys"] == [v * 2 + 1 for v in range(n)]
    assert dispatch.get_block_stats()[spec.key]["backend"] == "sequential"


def test_probe_declines_a_block_too_small_to_pay_for_it(monkeypatch):
    analysis, spec = dense_map()
    n = 64
    env = {"xs": list(range(n)), "ys": [0] * n, "big": lambda v: v + 1}
    plan = dispatch._plan_domain(spec.artifact, range(n))
    gate = dispatch.preflight.check(spec, env, None)
    # total work well under the floor: the slice would cost more than the block
    assert dispatch._measure_fraction(spec, plan, env, None, gate, 100.0, 8) is None


def _fed_probe(monkeypatch, serial_ns, parallel_ns, n=8000, t_ns=50_000.0, workers=12):
    _, spec = dense_map()
    env = {"xs": list(range(n)), "ys": [0] * n, "big": lambda v: v + 1}
    plan = dispatch._plan_domain(spec.artifact, range(n))
    gate = dispatch.preflight.check(spec, env, None)
    serial_samples = iter(serial_ns)
    parallel_samples = iter(parallel_ns)
    timing = {"started": False, "parallel": False}

    def clock():
        if not timing["started"]:
            timing.update(started=True, parallel=False)
            return 0
        timing["started"] = False
        return next(parallel_samples if timing["parallel"] else serial_samples)

    monkeypatch.setattr(dispatch.time, "perf_counter_ns", clock)
    monkeypatch.setattr(dispatch.os, "cpu_count", lambda: workers)
    monkeypatch.setattr(dispatch, "_warm_workers", lambda *args: None)
    ranges = []
    new_record = dispatch._new_record

    def record(spec, plan, ordinal, a, b):
        ranges.append((a, b))
        return new_record(spec, plan, ordinal, a, b)

    class InlinePool:
        def submit(self, fn, *args):
            timing["parallel"] = True
            future = Future()
            try:
                future.set_result(fn(*args))
            except BaseException as exc:
                future.set_exception(exc)
            return future

    monkeypatch.setattr(dispatch, "_new_record", record)
    monkeypatch.setattr(dispatch, "_ensure_pool", lambda count: InlinePool())
    fraction = dispatch._measure_fraction(spec, plan, env, None, gate, t_ns, workers)
    assert env["ys"] == [0] * n
    assert not dispatch._probe_lock.locked()
    return fraction, spec, ranges


@pytest.mark.parametrize("slow_sample", range(costmodel.SCALING_PROBE_SAMPLES))
def test_a_slow_serial_sample_cannot_falsely_promote_threads(monkeypatch, slow_sample):
    serial = [1_000_000] * costmodel.SCALING_PROBE_SAMPLES
    serial[slow_sample] = 5_000_000
    fraction, spec, ranges = _fed_probe(monkeypatch, serial, [12_000_000] * len(serial))
    assert fraction == 0.0
    assert fraction < costmodel.GIL_THREAD_MIN_FRACTION
    assert dispatch._scaling_lookup(spec, "thread") == 0.0
    assert ranges == ([(0, 20)] + [(20 * i, 20 * (i + 1)) for i in range(12)]) * len(serial)


def test_probe_compares_the_fastest_serial_and_parallel_samples(monkeypatch):
    fraction, spec, _ = _fed_probe(
        monkeypatch,
        [2_000_000, 1_000_000, 3_000_000, 2_000_000, 2_000_000],
        [6_000_000, 9_000_000, 3_000_000, 6_000_000, 6_000_000],
    )
    assert fraction == pytest.approx(costmodel.parallel_fraction(4.0, 12))
    assert fraction >= costmodel.GIL_THREAD_MIN_FRACTION
    assert dispatch._scaling_lookup(spec, "thread") == fraction


@pytest.mark.parametrize(
    "n,t_ns,workers,affordable",
    [
        (5199, 50_000.0, 12, False),
        (5200, 50_000.0, 12, True),
        (119, 2_000_000.0, 4, False),
        (120, 2_000_000.0, 4, True),
    ],
)
def test_probe_budget_counts_all_duplicated_iterations(monkeypatch, n, t_ns, workers, affordable):
    fraction, spec, ranges = _fed_probe(
        monkeypatch, [1_000_000] * 5, [2_000_000] * 5, n, t_ns, workers
    )
    if affordable:
        assert fraction is not None
        duplicated_ns = sum(b - a for a, b in ranges) * t_ns
        assert duplicated_ns * costmodel.SCALING_PROBE_MAX_SHARE == n * t_ns
        assert dispatch._probe_attempts(spec) == 1
    else:
        assert fraction is None
        assert ranges == []
        assert dispatch._probe_attempts(spec) == 0
        assert dispatch._scaling_lookup(spec, "thread") is None


# --- the store ---------------------------------------------------------------


@pytest.mark.parametrize("backend", ["thread", "process"])
def test_a_finished_dispatch_supersedes_the_probe(backend):
    # The probe fans a slice out to the pool size, so it measures the worker
    # count the dispatch will use rather than projecting up from two. It is
    # still a slice of one chunk under laboratory conditions; a finished
    # dispatch ran the whole block under real ones, so it supersedes.
    _, spec = dense_map()
    dispatch._scaling_store(spec, backend, 0.9, measured=True)
    dispatch._scaling_store(spec, backend, 0.2, measured=False)
    assert dispatch._scaling_lookup(spec, backend) == 0.2


@pytest.mark.parametrize("backend", ["thread", "process"])
def test_repeated_observations_are_smoothed(backend):
    _, spec = dense_map()
    dispatch._scaling_store(spec, backend, 1.0, measured=False)
    dispatch._scaling_store(spec, backend, 0.0, measured=False)
    assert dispatch._scaling_lookup(spec, backend) == pytest.approx(0.5)


def test_the_two_backends_do_not_share_a_slot():
    _, spec = dense_map()
    dispatch._scaling_store(spec, "thread", 0.1, measured=False)
    dispatch._scaling_store(spec, "process", 0.9, measured=False)
    assert dispatch._scaling_lookup(spec, "thread") == 0.1
    assert dispatch._scaling_lookup(spec, "process") == 0.9


def test_an_observation_expires_so_a_block_is_retried():
    _, spec = dense_map()
    key = (spec.key, "process")
    dispatch._scaling[key] = (0.0, dispatch._SCALING_MAX_USES, False)
    assert dispatch._scaling_lookup(spec, "process") is None
    assert key not in dispatch._scaling


def test_a_probe_expires_too_just_later():
    # Nothing here is permanent. A probe cannot know the machine was quiet while
    # it ran, so an entry that never expired would turn one bad sample into a
    # block that is sequential for the life of the process.
    _, spec = dense_map()
    key = (spec.key, "thread")
    dispatch._scaling[key] = (0.8, dispatch._SCALING_MAX_USES + 1, True)
    assert dispatch._scaling_lookup(spec, "thread") == 0.8, "a probe outlasts an observation"
    dispatch._scaling[key] = (0.8, dispatch._PROBE_MAX_USES, True)
    assert dispatch._scaling_lookup(spec, "thread") is None
    assert key not in dispatch._scaling


def test_one_bad_reading_cannot_pin_a_block_for_the_process(monkeypatch):
    # The failure this guards: a probe that ran while the machine was busy
    # reads near zero, and a block whose body scales perfectly well never
    # dispatches again.
    monkeypatch.setattr(dispatch, "free_threaded", lambda: False)
    analysis, spec = build(
        block(["cells[i].v = cells[i].v * 2.0 + 1.0"], header="for i in range(len(cells)):")
    )
    n = 4000
    env = {"cells": [Cell(float(v)) for v in range(n)]}
    dispatch._scaling_store(spec, "thread", 0.0, measured=True)

    backends = []
    for _ in range(dispatch._PROBE_MAX_USES + 2):
        dispatch._stats.clear()
        # keep the per-iteration cost fed: the calibration memo expires on its
        # own schedule, and this test is about the scaling entry, not that one
        dispatch._memo[spec.key] = (2_000.0, n, 0)
        run(spec, analysis, env)
        backends.append(dispatch.get_block_stats()[spec.key]["backend"])
    assert backends[0] == "sequential", "the bad reading should suppress the early runs"
    assert "thread" in backends, "a single bad reading pinned the block permanently"


def test_a_probe_that_cannot_run_alone_declines(monkeypatch):
    # Two probes at once each time the other's threads and agree that neither
    # body scales. Skipping leaves the block exactly where it was.
    analysis, spec = dense_map()
    n = 4000
    env = {"xs": list(range(n)), "ys": [0] * n, "big": lambda v: v + 1}
    plan = dispatch._plan_domain(spec.artifact, range(n))
    gate = dispatch.preflight.check(spec, env, None)
    dispatch._probe_lock.acquire()
    try:
        assert dispatch._measure_fraction(spec, plan, env, None, gate, 50_000.0, 8) is None
    finally:
        dispatch._probe_lock.release()
    assert (spec.key, "thread") not in dispatch._scaling


def test_an_impossible_reading_is_discarded_not_stored(monkeypatch):
    # A two-worker run of the same work cannot legitimately be much slower than
    # one worker; the slice is sized so the dispatch is a couple of percent.
    analysis, spec = dense_map()
    n = 4000
    env = {"xs": list(range(n)), "ys": [0] * n, "big": lambda v: v + 1}
    plan = dispatch._plan_domain(spec.artifact, range(n))
    gate = dispatch.preflight.check(spec, env, None)

    real_wait = dispatch.wait

    def slow_parallel(futures, *args, **kwargs):
        result = real_wait(futures, *args, **kwargs)
        time.sleep(0.05)  # stand in for another tenant on the machine
        return result

    monkeypatch.setattr(dispatch, "wait", slow_parallel)
    assert dispatch._measure_fraction(spec, plan, env, None, gate, 50_000.0, 8) is None
    assert (spec.key, "thread") not in dispatch._scaling


# --- routing -----------------------------------------------------------------


def _seed(spec, n, fraction, t_ns=20_000.0, measured=True, backend="thread"):
    dispatch._memo[spec.key] = (t_ns, n, 0)
    dispatch._scaling[(spec.key, backend)] = (fraction, 0, measured)


def test_a_measurably_scaling_map_is_promoted_to_thread(monkeypatch):
    monkeypatch.setattr(dispatch, "free_threaded", lambda: False)
    analysis, spec = dense_map()
    n = 2000
    _seed(spec, n, 0.9)
    env = {"xs": list(range(n)), "ys": [0] * n, "big": lambda v: v * 2 + 1}
    got = run(spec, analysis, env)
    assert got["ys"] == [v * 2 + 1 for v in range(n)]
    stats = dispatch.get_block_stats()[spec.key]
    assert stats["backend"] == "thread"
    assert stats["promoted_to_thread"]


def test_a_gil_bound_map_keeps_the_process_path(monkeypatch):
    monkeypatch.setattr(dispatch, "free_threaded", lambda: False)
    analysis, spec = dense_map()
    n = 2000
    _seed(spec, n, 0.1)
    env = {"xs": list(range(n)), "ys": [0] * n, "big": lambda v: v * 2 + 1}
    got = run(spec, analysis, env)
    assert got["ys"] == [v * 2 + 1 for v in range(n)]
    assert dispatch.get_block_stats()[spec.key]["backend"] == "process"


def test_an_unmeasured_map_keeps_the_process_path(monkeypatch):
    # Only a measurement promotes. Absent one the shape decides, as before.
    monkeypatch.setattr(dispatch, "free_threaded", lambda: False)
    monkeypatch.setattr(dispatch, "_measure_fraction", lambda *a, **k: None)
    analysis, spec = dense_map()
    n = 2000
    dispatch._memo[spec.key] = (20_000.0, n, 0)
    env = {"xs": list(range(n)), "ys": [0] * n, "big": lambda v: v * 2 + 1}
    run(spec, analysis, env)
    assert dispatch.get_block_stats()[spec.key]["backend"] == "process"


def test_a_measurement_does_not_promote_on_a_free_threaded_build(monkeypatch):
    # The measured promotion mirrors the free-threaded one rather than
    # compounding it. On a free-threaded build the rule that decides is the one
    # ADR 0013 measured - shared-container contention, not the GIL - and a body
    # light enough to fall through that branch is the one contention hurts most.
    monkeypatch.setattr(dispatch, "free_threaded", lambda: True)
    analysis, spec = dense_map()
    n = 2000
    # below FT_THREAD_MIN_NS, so the free-threaded branch declines to promote
    _seed(spec, n, 1.0, t_ns=costmodel.FT_THREAD_MIN_NS / 10)
    env = {"xs": list(range(n)), "ys": [0] * n, "big": lambda v: v * 2 + 1}
    got = run(spec, analysis, env)
    assert got["ys"] == [v * 2 + 1 for v in range(n)]
    stats = dispatch.get_block_stats()[spec.key]
    assert not stats["promoted_to_thread"]


def test_an_explicit_process_backend_is_never_promoted(monkeypatch):
    monkeypatch.setattr(dispatch, "free_threaded", lambda: False)
    analysis, spec = build(block(["ys[i] = big(xs[i])"], clauses="backend=process"))
    n = 2000
    _seed(spec, n, 1.0)
    env = {"xs": list(range(n)), "ys": [0] * n, "big": lambda v: v * 2 + 1}
    run(spec, analysis, env)
    assert dispatch.get_block_stats()[spec.key]["backend"] == "process"


def test_a_forced_process_backend_is_never_promoted(monkeypatch):
    monkeypatch.setattr(dispatch, "free_threaded", lambda: False)
    analysis, spec = dense_map()
    n = 2000
    _seed(spec, n, 1.0)
    env = {"xs": list(range(n)), "ys": [0] * n, "big": lambda v: v * 2 + 1}
    run(spec, analysis, env, backend="process")
    assert dispatch.get_block_stats()[spec.key]["backend"] == "process"


def test_a_thread_block_that_does_not_scale_stops_parallelising(monkeypatch):
    # The shape pins this one to THREAD, so the only question the gate can ask
    # is thread against sequential - and a body that holds the GIL loses it.
    monkeypatch.setattr(dispatch, "free_threaded", lambda: False)
    analysis, spec = build(
        block(["cells[i].v = cells[i].v * 2.0 + 1.0"], header="for i in range(len(cells)):")
    )
    assert dispatch._pick_backend(spec) == "thread"
    n = 4000
    env = {"cells": [Cell(float(v)) for v in range(n)]}
    expected = [v * 2.0 + 1.0 for v in range(n)]

    dispatch._memo[spec.key] = (2_000.0, n, 0)
    assert [c.v for c in run(spec, analysis, env)["cells"]] == expected
    assert dispatch.get_block_stats()[spec.key]["parallel_runs"] == 1

    dispatch.reset_runtime_state()
    _seed(spec, n, 0.0, t_ns=2_000.0, measured=False)
    assert [c.v for c in run(spec, analysis, env)["cells"]] == expected
    stats = dispatch.get_block_stats()[spec.key]
    assert stats["parallel_runs"] == 0
    assert stats["sequential_runs"] == 1


@pytest.mark.parametrize("free_threaded", [False, True])
@pytest.mark.parametrize("calibrated", [False, True])
@pytest.mark.parametrize("process_limit,thread_limit", [(8, 2), (2, 8)])
def test_promotion_resizes_threads_without_replaying_the_probe(
    monkeypatch, free_threaded, calibrated, process_limit, thread_limit
):
    monkeypatch.setattr(dispatch, "free_threaded", lambda: free_threaded)
    config.set_active(
        config.Config(
            defaults={"pool_size": 8},
            max_threads_per_block=thread_limit,
            max_processes_per_block=process_limit,
        )
    )
    _, spec = dense_map()
    n = 97
    if calibrated:
        dispatch._memo[spec.key] = (1_000_000.0, n, 0)
    dispatch._scaling[(spec.key, "thread")] = (0.9, 0, True)
    probe_ranges, dispatched = [], []
    real_probe, real_run = dispatch._probe_twin, dispatch._run_chunk_set

    def probe(spec, plan, bounds, env, module_globals):
        probe_ranges.append(bounds)
        real_probe(spec, plan, bounds, env, module_globals)
        return 1_000_000.0

    def chunks(spec, plan, bounds, env, module_globals, gate, workers, backend, deadline, stats):
        dispatched.append((workers, backend, bounds))
        return real_run(
            spec, plan, bounds, env, module_globals, gate, workers, backend, deadline, stats
        )

    monkeypatch.setattr(dispatch, "_probe_twin", probe)
    monkeypatch.setattr(dispatch, "_run_chunk_set", chunks)
    env = {"xs": list(range(n)), "ys": [-1] * n, "big": lambda v: v * 2 + 1}
    execute(spec, range(n), env)
    assert env["ys"] == [v * 2 + 1 for v in range(n)]
    workers, backend, ranges = dispatched[0]
    assert workers == thread_limit
    assert backend == "thread"
    assert len(ranges) <= thread_limit * costmodel.CHUNKS_PER_WORKER
    covered = [i for a, b in probe_ranges + ranges for i in range(a, b)]
    assert covered == list(range(n))
    assert dispatch.get_block_stats()[spec.key]["workers"] == thread_limit


def test_slice_probe_respects_the_thread_limit_before_promotion(monkeypatch):
    monkeypatch.setattr(dispatch, "free_threaded", lambda: False)
    config.set_active(config.Config(defaults={"pool_size": 8}, max_threads_per_block=2))
    _, spec = dense_map()
    n = 96
    dispatch._memo[spec.key] = (1_000_000.0, n, 0)
    probed = []

    def fraction(spec, plan, env, module_globals, gate, t_ns, workers):
        probed.append(workers)
        return 0.9

    monkeypatch.setattr(dispatch, "_measure_fraction", fraction)
    env = {"xs": list(range(n)), "ys": [-1] * n, "big": lambda v: v + 1}
    execute(spec, range(n), env)
    assert probed == [2]
    assert env["ys"] == [v + 1 for v in range(n)]


def test_one_thread_cannot_run_a_multiworker_probe(monkeypatch):
    _, spec = dense_map()
    n = 8000
    env = {"xs": list(range(n)), "ys": [0] * n, "big": lambda v: v + 1}
    plan = dispatch._plan_domain(spec.artifact, range(n))
    gate = dispatch.preflight.check(spec, env, None)

    def unexpected_pool(*args):
        raise AssertionError("single-worker probe must decline before creating a pool")

    monkeypatch.setattr(dispatch, "_ensure_pool", unexpected_pool)
    assert dispatch._measure_fraction(spec, plan, env, None, gate, 50_000.0, 1) is None
    assert dispatch._probe_attempts(spec) == 0
