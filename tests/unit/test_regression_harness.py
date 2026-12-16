from __future__ import annotations

import importlib
import json
import queue
import sys
from pathlib import Path

import pytest


@pytest.fixture
def gate(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "benchmarks"))
    return importlib.import_module("regression_gate")


def test_comparison_alternates_every_rep_and_closes_both_runners(gate, monkeypatch):
    events = []

    class Runner:
        def __init__(self, repo, workload, regime, warmup):
            self.label = str(repo)
            self.identity = {"python": "same", "native": False, "fingerprint": None}
            events.append(("start", self.label, workload, regime, warmup))

        def sample(self):
            events.append(("sample", self.label))
            return 1.0, "sequential"

        def close(self):
            events.append(("close", self.label))

    monkeypatch.setattr(gate, "_Runner", Runner)
    result = gate._compare(Path("base"), Path("current"), 4, "steady", 3, 12)
    assert result == ([1.0] * 3, [1.0] * 3, "sequential", "sequential")
    assert events == [
        ("start", "base", 4, "steady", 12),
        ("start", "current", 4, "steady", 12),
        *(("sample", label) for _ in range(3) for label in ("base", "current")),
        ("close", "current"),
        ("close", "base"),
    ]


@pytest.mark.parametrize("field", ["python", "native", "fingerprint"])
def test_environment_mismatch_prevents_measurement(gate, monkeypatch, field):
    closed = []

    class Runner:
        def __init__(self, repo, *args):
            self.repo = repo
            self.identity = {"python": "same", "native": False, "fingerprint": None}
            self.identity[field] = str(repo)

        def sample(self):
            raise AssertionError("Mismatched environments must not be measured")

        def close(self):
            closed.append(self.repo)

    monkeypatch.setattr(gate, "_Runner", Runner)
    with pytest.raises(RuntimeError, match="environments differ"):
        gate._compare(Path("base"), Path("current"), 0, "cold", 2, 12)
    assert closed == [Path("current"), Path("base")]


def test_runner_failure_aborts_comparison_and_closes_processes(gate, monkeypatch):
    closed = []

    class Runner:
        identity = {"python": "same", "native": False, "fingerprint": None}

        def __init__(self, repo, *args):
            self.repo = repo

        def sample(self):
            raise RuntimeError("worker failed")

        def close(self):
            closed.append(self.repo)

    monkeypatch.setattr(gate, "_Runner", Runner)
    with pytest.raises(RuntimeError, match="worker failed"):
        gate._compare(Path("base"), Path("current"), 0, "cold", 3, 12)
    assert closed == [Path("current"), Path("base")]


def test_incomplete_or_empty_comparison_cannot_pass(gate):
    assert gate._report([], 1.0, 1.0) == 2
    rows = [(w[0], [1.0], [1.0], "sequential", "sequential") for w in gate.WORKLOADS]
    assert gate._report(rows[:-1], 1.0, 1.0) == 2
    rows[0] = (rows[0][0], [1.0, 1.0], [1.0], "sequential", "sequential")
    assert gate._report(rows, 1.0, 1.0) == 2


def test_routing_approval_is_scoped_and_requires_a_win(gate, monkeypatch):
    base = "d98c60941238fe56264a27c1595c3a310b6bd258"
    monkeypatch.setenv("GITHUB_REPOSITORY", "fcmv/lucen")
    monkeypatch.setenv("GITHUB_REF", "refs/pull/18/merge")
    for regime in ("cold", "steady"):
        for name, *_ in gate.WORKLOADS:
            target = "thread" if name == "gil-releasing map" else "sequential"
            allowed = name == "gil-releasing map" or (
                regime == "cold" and name in ("medium map", "nested heavy")
            )
            rows = [(w[0], [1.0], [1.0], "process", "process") for w in gate.WORKLOADS]
            index = next(i for i, row in enumerate(rows) if row[0] == name)
            for timing in (0.9, 1.0, 1.01):
                rows[index] = (name, [1.0], [timing], "process", target)
                expected = 0 if allowed and timing < 1 else 1
                assert gate._report(rows, 1.0, 1.0, base, regime) == expected
    assert not gate._approved_routes("other", "cold")
    monkeypatch.setenv("GITHUB_REF", "refs/pull/19/merge")
    assert not gate._approved_routes(base, "cold")
    monkeypatch.setenv("GITHUB_REF", "refs/pull/18/merge")
    monkeypatch.setenv("GITHUB_REPOSITORY", "other/lucen")
    assert not gate._approved_routes(base, "steady")


def test_complete_comparison_still_uses_existing_speed_and_drift_limits(gate):
    rows = [(w[0], [1.0], [1.0], "sequential", "sequential") for w in gate.WORKLOADS]
    assert gate._report(rows, 1.0, 1.0) == 0
    assert gate._report(rows, 1.0, 2.0) == 2
    rows[0] = (rows[0][0], [1.0], [1.16], "sequential", "sequential")
    assert gate._report(rows, 1.0, 1.0) == 1


@pytest.mark.parametrize("message", [None, "[]", "invalid json"])
def test_invalid_runner_responses_fail_loudly(gate, message):
    import io

    runner = gate._Runner.__new__(gate._Runner)
    runner.messages = queue.Queue()
    runner.messages.put(message)
    runner.stderr = io.StringIO("worker error")
    with pytest.raises((RuntimeError, json.JSONDecodeError)):
        runner._receive()


@pytest.mark.parametrize("sample", [0, -1, float("nan"), float("inf"), True, "1"])
def test_invalid_sample_cannot_be_scored(gate, monkeypatch, sample):
    import io
    from types import SimpleNamespace

    runner = gate._Runner.__new__(gate._Runner)
    runner.process = SimpleNamespace(stdin=io.StringIO())
    monkeypatch.setattr(runner, "_receive", lambda: {"sample": sample, "backend": "sequential"})
    with pytest.raises(RuntimeError, match="Invalid benchmark sample"):
        runner.sample()


def test_main_returns_nonzero_when_a_workload_fails(gate, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["regression_gate.py", "--pairs", "1", "--reps", "1"])
    monkeypatch.setattr(gate, "_snapshot", lambda *args: None)
    monkeypatch.setattr(gate.harness, "canary", lambda: 1.0)
    monkeypatch.setattr(gate.harness, "require_repo_lucen", lambda: tmp_path)

    def fail(*args):
        raise RuntimeError("runner failed")

    monkeypatch.setattr(gate, "_compare", fail)
    assert gate.main() == 2
