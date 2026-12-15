from __future__ import annotations

import ast
import copy

import pytest

from lucen.analysis.rewriter import analyze_source
from lucen.analysis.scanner import scan_source
from lucen.analysis.selector import select
from lucen.codegen import generate
from lucen.execution import dispatch
from lucen.support import config
from lucen.support.errors import (
    ParallelWriteConflictError,
    clear_fallback_report,
    get_fallback_report,
)


@pytest.fixture(autouse=True)
def clean_state():
    previous = config.active()
    config.set_active(config.Config())
    dispatch.reset_runtime_state()
    clear_fallback_report()
    yield
    dispatch.reset_runtime_state()
    clear_fallback_report()
    config.set_active(previous)


def execute(source, env):
    analysis = analyze_source(source, scan_source(source, "wave.py"), "wave.py")[0]
    decision = select(analysis, workers=2)
    artifact = generate(analysis, decision, "wave.py")
    assert artifact is not None
    spec = dispatch.make_spec(analysis, decision, artifact)
    iterable_node = analysis.for_node.iter
    if artifact.domain == "enumerate":
        iterable_node = iterable_node.args[0]
    iterable = eval(ast.unparse(iterable_node), dict(env))
    return dispatch.execute(spec, iterable, env, force_backend="thread")


def test_descending_dag_order_falls_back_without_changing_results():
    source = (
        "# LUCEN START calibrate=false, grainsize=2\n"
        "for i in range(15, 0, -1):\n    out[i] = out[i // 2] + 1\n# LUCEN END\n"
    )
    env = {"out": [1] + [0] * 15}
    gold = copy.deepcopy(env)
    exec(source, gold)
    execute(source, env)
    assert env["out"] == gold["out"]
    assert get_fallback_report()[-1].error == "WavefrontOrder"


@pytest.mark.parametrize("order", [None, lambda index: -index])
def test_missing_or_descending_order_keys_use_the_sequential_twin(order):
    source = (
        "# LUCEN START calibrate=false, depend=acyclic(order=bucket), grainsize=2\n"
        "for i in range(len(srcs)):\n    out[i] = out[srcs[i]] + 1\n# LUCEN END\n"
    )
    env = {"srcs": [0, 0, 1, 2], "out": [0] * 4}
    if order is not None:
        env["bucket"] = order
    gold = copy.deepcopy(env)
    exec(source, gold)
    execute(source, env)
    assert env["out"] == gold["out"]
    assert get_fallback_report()[-1].error == "WavefrontOrder"


def test_enumerated_wavefront_buckets_preserve_python_results_and_loop_targets():
    source = (
        "# LUCEN START calibrate=false, depend=acyclic(order=bucket), grainsize=2\n"
        "for i, value in enumerate(values):\n    out[i] = out[srcs[i]] + value\n# LUCEN END\n"
    )
    env = {
        "srcs": [0, 0, 0, 0, 2, 2],
        "out": [0] * 6,
        "values": [0, 0, 1, 1, 2, 2],
        "bucket": lambda index: index // 2,
    }
    gold = copy.deepcopy(env)
    exec(source, gold)
    result = execute(source, env)
    assert env["out"] == gold["out"]
    assert result == (gold["i"], gold["value"])


def test_wavefront_rejects_overlapping_writes_after_preserving_completed_buckets():
    source = (
        "# LUCEN START calibrate=false, depend=acyclic(order=bucket), grainsize=1\n"
        "for i in range(len(dest)):\n    out[dest[i]] = out[srcs[i]] + 1\n# LUCEN END\n"
    )
    env = {
        "dest": [0, 1, 0, 0],
        "srcs": [4] * 4,
        "out": [0, 0, 0, 0, 10],
        "bucket": lambda index: index // 2,
    }
    with pytest.raises(ParallelWriteConflictError, match="written twice"):
        execute(source, env)
    assert env["out"] == [11, 11, 0, 0, 10]


@pytest.mark.parametrize("grain", [1, 128])
def test_wavefront_body_failure_preserves_the_sequential_prefix(grain):
    def risky(index):
        if index == 3:
            raise ValueError("bad element")
        return index

    source = (
        f"# LUCEN START calibrate=false, grainsize={grain}\n"
        "for i in range(1, 8):\n    out[i] = out[i // 2] + risky(i)\n# LUCEN END\n"
    )
    env = {"out": [1] + [0] * 7, "risky": risky}
    gold = copy.deepcopy(env)
    with pytest.raises(ValueError, match="bad element"):
        exec(source, gold)
    with pytest.raises(ValueError, match="bad element"):
        execute(source, env)
    assert env["out"] == gold["out"]
