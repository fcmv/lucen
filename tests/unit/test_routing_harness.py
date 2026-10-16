from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest


@pytest.fixture
def routing(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "benchmarks"))
    return importlib.import_module("routing_check")


def samples(routing):
    return {
        label: routing.harness.Sample([elapsed, elapsed], [backend, backend])
        for label, elapsed, backend in (
            ("sequential", 1.0, "sequential"),
            ("thread", 2.0, "thread"),
            ("process", 3.0, "process"),
            ("gate", 1.0, "sequential"),
        )
    }


@pytest.mark.parametrize("regime,warmup", [("cold", 0), ("steady", 12)])
def test_routing_uses_approved_warmups_and_preserves_reps(routing, monkeypatch, regime, warmup):
    requests = []

    def measure(runs, **kwargs):
        requests.append((tuple(runs), kwargs))
        return samples(routing)

    monkeypatch.setattr(routing.harness, "measure_interleaved", measure)
    row = routing._routing_row(None, None, None, 10, regime, 7)
    assert requests == [
        (
            ("sequential", "thread", "process", "gate"),
            {"regime": regime, "reps": 7, "warmup": warmup},
        )
    ]
    assert row[-1] == []
    assert routing._print_verdict(regime, [("map", *row)]) == 0


@pytest.mark.parametrize("label", ["sequential", "thread", "process", "gate"])
@pytest.mark.parametrize("unstable", [False, True])
def test_noisy_or_unsettled_rows_are_inconclusive(routing, monkeypatch, label, unstable):
    fed = samples(routing)
    sample = fed[label]
    if unstable:
        sample.backends[0] = "process" if label == "gate" else "sequential"
        if label == "sequential":
            sample.backends[0] = "thread"
    else:
        sample.times[1] = sample.times[0] * 2.51
    monkeypatch.setattr(routing.harness, "measure_interleaved", lambda *args, **kwargs: fed)
    row = routing._routing_row(None, None, None, 10, "steady", 7)
    assert row[-1]
    assert routing._print_verdict("steady", [("map", *row)]) == 2


def test_clean_routing_mismatch_fails(routing):
    fed = samples(routing)
    fed["gate"].backends = ["thread", "thread"]
    row = ("map", {key: fed[key] for key in routing.BACKENDS}, "sequential", fed["gate"], [])
    assert routing._print_verdict("cold", [row]) == 1
    assert routing.harness.CANARY_DRIFT_LIMIT == 0.15
    assert routing.harness.SPREAD_LIMIT == 2.5
    assert routing.harness.MATCH_MARGIN == 1.10


@pytest.mark.parametrize("flags,expected", [([], 0), (["gate spread 3.0x"], 2)])
def test_main_propagates_measurement_verdict(routing, monkeypatch, flags, expected):
    monkeypatch.setattr(sys, "argv", ["routing_check.py", "--regime", "steady", "--reps", "7"])
    monkeypatch.setattr(routing, "WORKLOADS", [("map", 10, "source", None)])
    monkeypatch.setattr(routing, "build_spec", lambda source: (None, None, object()))
    monkeypatch.setattr(
        routing, "_correctness", lambda *args: dict.fromkeys(("seq", "thr", "proc", "gate"), True)
    )
    fed = samples(routing)
    monkeypatch.setattr(
        routing,
        "_routing_row",
        lambda *args: (
            {key: fed[key] for key in routing.BACKENDS},
            "sequential",
            fed["gate"],
            flags,
        ),
    )
    monkeypatch.setattr(routing.harness, "require_repo_lucen", lambda: None)
    monkeypatch.setattr(routing.harness, "canary", lambda: 1.0)
    monkeypatch.setattr(routing.harness, "shutdown", lambda: None)
    assert routing.main() == expected


def test_missing_artifact_cannot_silently_pass(routing, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["routing_check.py", "--regime", "cold"])
    monkeypatch.setattr(routing, "WORKLOADS", [("missing", 10, "source", None)])
    monkeypatch.setattr(routing, "build_spec", lambda source: (None, None, None))
    monkeypatch.setattr(routing.harness, "require_repo_lucen", lambda: None)
    monkeypatch.setattr(routing.harness, "canary", lambda: 1.0)
    monkeypatch.setattr(routing.harness, "shutdown", lambda: None)
    assert routing.main() == 1
