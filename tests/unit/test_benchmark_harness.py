"""Benchmark alternatives must not train each other's adaptive gate."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

from lucen.execution import dispatch, process_backend

KEY = ("bench.py", 1)


@pytest.fixture
def harness(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "benchmarks"))
    module = importlib.import_module("harness")
    monkeypatch.setattr(module.time, "sleep", lambda _: None)
    for name in ("_memo", "_scaling", "_probes", "_collected", "_stats"):
        monkeypatch.setattr(dispatch, name, {})
    monkeypatch.setattr(dispatch, "_pool", None)
    monkeypatch.setattr(process_backend, "_pool", None)
    monkeypatch.setattr(process_backend, "_warmup_ns", 123_000_000.0)
    monkeypatch.setattr(process_backend, "_spawn_safety", {})
    return module


class Pool:
    def __init__(self):
        self.stops = 0

    def shutdown(self, wait=True):
        assert wait
        self.stops += 1


def test_cold_reset_drops_both_pools_and_the_measured_startup_cost(harness):
    threads, processes = Pool(), Pool()
    dispatch._pool = threads
    process_backend._pool = processes
    dispatch._memo[KEY] = (20_000.0, 4000, 0)
    dispatch._scaling[(KEY, "thread")] = (0.9, 0, True)
    dispatch._probes[KEY] = 1
    dispatch._stats[KEY] = {"runs": 7}
    dispatch._collected[KEY] = [(0, ValueError())]
    process_backend._spawn_safety["script.py"] = (True, "")

    harness._reset(cold=True)

    assert threads.stops == processes.stops == 1
    assert dispatch._pool is process_backend._pool is None
    assert process_backend._warmup_ns is None
    assert process_backend._spawn_safety == {}
    assert all(
        getattr(dispatch, name) == {}
        for name in ("_memo", "_scaling", "_probes", "_collected", "_stats")
    )


@pytest.mark.parametrize("interleaved", [False, True])
def test_each_cold_rep_starts_without_history_or_pools(harness, interleaved):
    pools = []
    calls = []

    def run():
        assert dispatch._memo == dispatch._stats == dispatch._scaling == {}
        assert dispatch._pool is process_backend._pool is None
        assert process_backend._warmup_ns is None
        dispatch._memo[KEY] = (20_000.0, 4000, 0)
        dispatch._stats[KEY] = {"runs": 1}
        dispatch._scaling[(KEY, "thread")] = (0.9, 0, True)
        dispatch._pool = Pool()
        process_backend._pool = Pool()
        process_backend._warmup_ns = 500_000_000.0
        pools.extend((dispatch._pool, process_backend._pool))
        calls.append("thread")
        return "thread"

    if interleaved:
        samples = harness.measure_interleaved(
            {"forced": run, "gate": run}, regime=harness.COLD, reps=3, warmup=4
        )
        assert len(calls) == 6
        assert all(sample.backends == ["thread"] * 3 for sample in samples.values())
    else:
        sample = harness.measure(run, regime=harness.COLD, reps=3, warmup=4)
        assert len(calls) == 3
        assert sample.backends == ["thread"] * 3
    assert all(pool.stops == 1 for pool in pools)
    assert process_backend._warmup_ns == 123_000_000.0


def test_steady_alternatives_keep_only_their_own_history_and_pools(harness):
    counts = {"forced": 0, "gate": 0}
    calls = []
    pools = {}
    dispatch._memo[KEY] = (99.0, 4000, 0)

    def run(label):
        prior = counts[label]
        if prior:
            assert dispatch._memo[KEY] == (float(prior), 4000, 0)
            assert dispatch._stats[KEY]["runs"] == prior
            assert dispatch._scaling[(KEY, "thread")] == (prior / 10.0, 0, True)
            assert dispatch._probes[KEY] == prior
            assert (dispatch._pool, process_backend._pool) == pools[label]
            assert process_backend._warmup_ns == (100.0 if label == "forced" else 200.0)
        else:
            assert dispatch._memo == dispatch._stats == dispatch._scaling == {}
            assert dispatch._pool is process_backend._pool is None
            assert process_backend._warmup_ns is None
            pools[label] = (Pool(), Pool())
            dispatch._pool, process_backend._pool = pools[label]
        counts[label] += 1
        current = counts[label]
        dispatch._memo[KEY] = (float(current), 4000, 0)
        dispatch._stats[KEY] = {"runs": current}
        dispatch._scaling[(KEY, "thread")] = (current / 10.0, 0, True)
        dispatch._probes[KEY] = current
        process_backend._warmup_ns = 100.0 if label == "forced" else 200.0
        calls.append(label)
        return "process" if label == "forced" else "sequential"

    samples = harness.measure_interleaved(
        {"forced": lambda: run("forced"), "gate": lambda: run("gate")},
        regime=harness.STEADY,
        reps=3,
        warmup=4,
    )

    assert counts == {"forced": 7, "gate": 7}
    assert calls == ["forced", "gate"] * 7
    assert samples["forced"].backends == ["process"] * 3
    assert samples["gate"].backends == ["sequential"] * 3
    assert all(pool.stops == 1 for pair in pools.values() for pool in pair)
    assert dispatch._memo[KEY] == (99.0, 4000, 0)
    assert process_backend._warmup_ns == 123_000_000.0


def test_failed_measurement_closes_its_pools_and_restores_the_caller(harness):
    threads, processes = Pool(), Pool()
    caller_memo = dispatch._memo
    caller_threads, caller_processes = Pool(), Pool()
    dispatch._pool, process_backend._pool = caller_threads, caller_processes

    def fail():
        dispatch._pool, process_backend._pool = threads, processes
        process_backend._warmup_ns = 500_000_000.0
        raise ValueError("benchmark failed")

    with pytest.raises(ValueError, match="benchmark failed"):
        harness.measure(fail, regime=harness.STEADY)

    assert threads.stops == processes.stops == 1
    assert caller_threads.stops == caller_processes.stops == 0
    assert dispatch._memo is caller_memo
    assert dispatch._pool is caller_threads
    assert process_backend._pool is caller_processes
    assert process_backend._warmup_ns == 123_000_000.0


def test_state_isolation_supports_baselines_without_scaling_measurements(harness, monkeypatch):
    monkeypatch.delattr(dispatch, "_scaling")
    monkeypatch.delattr(dispatch, "_probes")
    monkeypatch.delattr(process_backend, "_warmup_ns")
    state = harness._RuntimeState()

    with state.activate():
        assert not hasattr(dispatch, "_scaling")
        assert not hasattr(dispatch, "_probes")
        assert not hasattr(process_backend, "_warmup_ns")

    state.close()
    assert not hasattr(dispatch, "_scaling")
    assert not hasattr(dispatch, "_probes")
    assert not hasattr(process_backend, "_warmup_ns")
