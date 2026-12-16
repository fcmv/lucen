from __future__ import annotations

from concurrent.futures import Future

import pytest

from lucen.analysis.rewriter import analyze_source
from lucen.analysis.scanner import scan_source
from lucen.analysis.selector import select
from lucen.codegen import generate
from lucen.execution import dispatch
from lucen.support import config


@pytest.fixture(autouse=True)
def clean_state():
    config.set_active(config.Config())
    dispatch.reset_runtime_state()
    yield
    dispatch.shutdown()
    dispatch.reset_runtime_state()
    config.set_active(config.Config())


def build(source):
    analysis = analyze_source(source, scan_source(source, "prefix.py"), "prefix.py")[0]
    decision = select(analysis, workers=4)
    return dispatch.make_spec(analysis, decision, generate(analysis, decision, "prefix.py"))


def _completed_out_of_order(pool, job, items, spec):
    futures = []
    for idx, (a, b) in reversed(items):
        future = Future()
        try:
            future.set_result(job(idx, a, b))
        except BaseException as exc:
            future.set_exception(exc)
        futures.append(future)
    return futures


def test_later_failure_cannot_cancel_the_queued_prefix(monkeypatch):
    source = (
        "# LUCEN START calibrate=false, backend=thread(pool_size=2, chunks=4)\n"
        "for i in range(len(xs)):\n    ys[i] = 100 // xs[i]\n# LUCEN END\n"
    )
    spec = build(source)
    queued = []
    real_wait = dispatch.wait

    def submit(pool, job, items, spec):
        for idx, (a, b) in items:
            queued.append((Future(), job, (idx, a, b)))
        return [entry[0] for entry in queued]

    def finish(index):
        future, job, args = queued[index]
        if future.set_running_or_notify_cancel():
            try:
                future.set_result(job(*args))
            except BaseException as exc:
                future.set_exception(exc)

    def ordered_wait(futures, **kwargs):
        if "return_when" in kwargs:
            finish(2)
        else:
            finish(0)
            finish(1)
            assert queued[3][0].cancelled()
        return real_wait(futures, **kwargs)

    monkeypatch.setattr(dispatch, "_submit_all", submit)
    monkeypatch.setattr(dispatch, "wait", ordered_wait)
    env = {"xs": [2] * 40, "ys": [-1] * 40}
    env["xs"][25] = 0
    with pytest.raises(ZeroDivisionError):
        dispatch.execute(spec, range(40), env, force_backend="thread")
    assert env["ys"] == [50] * 25 + [-1] * 15


@pytest.mark.parametrize(
    "backend,reverse",
    [
        ("thread", False),
        ("process", False),
        ("promoted", False),
        ("thread", True),
        ("promoted", True),
    ],
)
@pytest.mark.parametrize("failure", [0, 1, 23, 24, 47, 95])
def test_fallible_map_preserves_python_exception_prefix(monkeypatch, backend, failure, reverse):
    source = "# LUCEN START\nfor i in range(len(xs)):\n    ys[i] = 100 // xs[i]\n# LUCEN END\n"
    spec = build(source)
    n = 96
    xs = [2] * n
    xs[failure] = 0
    expected = {"xs": xs[:], "ys": [-1] * n}
    with pytest.raises(ZeroDivisionError):
        exec(source, expected)
    env = {"xs": xs[:], "ys": [-1] * n}
    dispatch._memo[spec.key] = (1_000_000.0, n, 0)
    dispatch._scaling[(spec.key, "thread")] = (0.9, 0, True)
    monkeypatch.setattr(dispatch, "free_threaded", lambda: False)
    if reverse:
        monkeypatch.setattr(dispatch, "_submit_all", _completed_out_of_order)
    with pytest.raises(ZeroDivisionError):
        dispatch.execute(
            spec, range(n), env, force_backend=None if backend == "promoted" else backend
        )
    assert env["ys"] == expected["ys"]
    assert dispatch.get_block_stats()[spec.key]["backend"] == (
        "thread" if backend == "promoted" else backend
    )
