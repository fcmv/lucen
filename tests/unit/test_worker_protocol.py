from __future__ import annotations

import array
import ast
import pickle
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from types import SimpleNamespace

import pytest

from lucen.execution import nested_guard
from lucen.execution import process_backend as process
from lucen.execution.runtime import SKIP
from lucen.support.errors import MidRunSerializationError, ParallelTimeoutError


@pytest.mark.parametrize("kind", ["list", "dict", ("array", "d"), ("bytes",), "unknown"])
def test_worker_initializes_output_without_aliasing(kind):
    first = process._make_slab(kind, 3)
    second = process._make_slab(kind, 3)
    assert first is not second
    if kind == "dict":
        assert first == {}
    elif kind == ("array", "d"):
        assert isinstance(first, array.array)
        assert list(first) == [0.0] * 3
    elif kind == ("bytes",):
        assert first == bytearray(3)
    else:
        assert first == [SKIP] * 3


@pytest.mark.parametrize("deadline", [None, 0.0])
def test_worker_protocol_preserves_results_errors_and_deadlines(deadline):
    source = (
        "def protocol(_plx_indices, _plx_seq, out, sums, _plx_errors, "
        "_plx_clock, _plx_deadline, _plx_timeout_error, _plx_progress, active):\n"
        "    for i in _plx_indices:\n"
        "        out[i] = _plx_seq[i] * 2\n"
        "        sums[i] = active()\n"
        "        _plx_progress(i)\n"
        "    if _plx_clock() > _plx_deadline:\n"
        "        _plx_errors.append((0, _plx_timeout_error))\n"
        "        raise _plx_timeout_error\n"
    )
    params = (
        "_plx_indices",
        "_plx_seq",
        "out",
        "sums",
        "_plx_errors",
        "_plx_clock",
        "_plx_deadline",
        "_plx_timeout_error",
        "_plx_progress",
        "active",
    )
    values = {"_plx_seq": process._OffsetSeq([3, 5], 0), "active": nested_guard.active}
    meta = {
        "bounds": (0, 2),
        "indices": [0, 1],
        "slabs": [("out", "list")],
        "sites": ["sums"],
        "deadline": deadline,
        "timeout_error": ParallelTimeoutError("expired", file="job.py", line=1),
    }
    slabs, sites, errors, error = process._run_chunk_task(
        source, "protocol", params, pickle.dumps((values, meta))
    )
    assert slabs == {"out": [6, 10]}
    assert sites == {"sums": [True, True]}
    assert not nested_guard.active()
    if deadline is None:
        assert errors == []
        assert error is None
    else:
        assert isinstance(error, ParallelTimeoutError)
        assert len(errors) == 1 and errors[0][0] == 0
        assert isinstance(errors[0][1], ParallelTimeoutError)


def test_worker_rejects_an_unreadable_payload():
    with pytest.raises(process._PayloadUnpicklable, match="UnpicklingError"):
        process._run_chunk_task("", "unused", (), b"invalid pickle")


def test_worker_compilation_cache_reuses_the_same_function():
    source = "def cached_protocol(value):\n    return value * 3\n"
    first = process._compiled(source, "cached_protocol")
    assert first(7) == 21
    assert process._compiled(source, "cached_protocol") is first


def test_unpicklable_exceptions_retain_their_type_and_message():
    class LocalError(Exception):
        pass

    proxy = process._picklable(LocalError("bad row"))
    assert isinstance(proxy, process._ExceptionProxy)
    restored = process._rehydrate(pickle.loads(pickle.dumps(proxy)))
    assert isinstance(restored, RuntimeError)
    assert "LocalError: bad row" in str(restored)
    assert "not picklable" in str(restored)


@pytest.mark.parametrize(
    "module, name",
    [("builtins", "ValueError"), ("builtins", "str"), ("absent_worker_module", "Error")],
)
def test_exception_proxies_are_reconstructed_only_as_exception_types(module, name):
    restored = process._rehydrate(process._ExceptionProxy(module, name, "bad row"))
    expected = ValueError if name == "ValueError" else RuntimeError
    assert isinstance(restored, expected)
    assert "bad row" in str(restored)


@pytest.mark.parametrize(
    "failure",
    [process._PayloadUnpicklable("cannot import helper"), BrokenProcessPool("worker died")],
)
def test_broken_worker_results_recycle_the_pool_and_request_fallback(monkeypatch, failure):
    recycled = []
    monkeypatch.setattr(process, "_recycle", lambda: recycled.append(True))
    future = Future()
    future.set_exception(failure)
    with pytest.raises(MidRunSerializationError, match="sequentially"):
        process._records_of(
            {future}, {future: (1, 0, 2)}, SimpleNamespace(filename="job.py", line=1), None
        )
    assert recycled == [True]


def test_cancelled_worker_results_are_not_committed():
    cancelled = Future()
    cancelled.cancel()
    assert process._records_of({cancelled}, {}, None, None) == []


@pytest.mark.parametrize(
    "expression, safe",
    [
        ("{'x': [1, -2], 'y': (3,)}", True),
        ("{**other}", False),
        ("[helper()]", False),
        ("{1, 2}", True),
    ],
)
def test_spawn_safety_distinguishes_literals_from_import_time_work(expression, safe):
    assert process._literal_only(ast.parse(expression, mode="eval").body) is safe


@pytest.mark.parametrize(
    "source, safe",
    [
        ("value: int", True),
        ("value: int = 3", True),
        ("value: int = compute()", False),
        ("'module docs'", True),
        ("while True: pass", False),
    ],
)
def test_spawn_safety_checks_annotated_assignments_and_top_level_work(source, safe):
    assert process._import_time_safe(ast.parse(source).body[0]) is safe


def test_spawn_scan_handles_missing_entry_files_and_non_spawn_hosts(monkeypatch):
    monkeypatch.setattr(process, "_spawn_safety", {})
    monkeypatch.setattr(process, "_start_method", lambda: "fork")
    assert process._spawn_entry_safe() == (True, "")
    monkeypatch.setattr(process, "_start_method", lambda: "spawn")
    monkeypatch.setitem(
        process.sys.modules, "__main__", SimpleNamespace(__file__="absent_entry_file.py")
    )
    assert process._spawn_entry_safe() == (True, "")
    assert process._spawn_safety["absent_entry_file.py"] == (True, "")


def test_failed_pool_warmup_does_not_hide_the_later_dispatch_error():
    class UnavailablePool:
        def submit(self, *_args):
            raise BrokenProcessPool("unavailable")

    pool = UnavailablePool()
    process._warm(pool, 2)
    with pytest.raises(BrokenProcessPool, match="unavailable"):
        pool.submit(None)


def test_failed_parent_roundtrip_still_requires_worker_decoding():
    assert process._pickle_stable(b"invalid pickle")
    with pytest.raises(process._PayloadUnpicklable):
        process._run_chunk_task("", "unused", (), b"invalid pickle")


def test_unsliceable_arguments_are_kept_whole():
    class Unsliceable:
        def __getitem__(self, key):
            raise TypeError("no slices")

    assert not process._supports_slice(Unsliceable())


def dispatch_bundle(env):
    from lucen.analysis.rewriter import analyze_source
    from lucen.analysis.scanner import scan_source
    from lucen.analysis.selector import select
    from lucen.codegen import generate
    from lucen.execution import dispatch, preflight

    source = "# LUCEN START calibrate=false\nfor i in range(len(xs)):\n    ys[i] = xs[i] * 2\n# LUCEN END\n"
    analysis = analyze_source(source, scan_source(source, "worker.py"), "worker.py")[0]
    decision = select(analysis, workers=2)
    artifact = generate(analysis, decision, "worker.py")
    spec = dispatch.make_spec(analysis, decision, artifact)
    plan = dispatch._plan_domain(artifact, range(len(env["xs"])))
    return spec, plan, preflight.GateResult(), dispatch._fresh_stats()


def test_later_serialization_failure_cancels_already_submitted_chunks(monkeypatch):
    env = {"xs": [1, 2, 3, 4], "ys": [0] * 4}
    spec, plan, gate, stats = dispatch_bundle(env)
    future = Future()
    monkeypatch.setattr(
        process, "_ensure_pool", lambda workers: SimpleNamespace(submit=lambda *args: future)
    )
    monkeypatch.setattr(process, "_spawn_entry_safe", lambda: (True, ""))
    real_pickle = process._pickle_problem

    def fail_later(bundle):
        if len(bundle) == 2 and bundle[1]["bounds"] == (2, 4):
            return "cannot pickle later input", None
        return real_pickle(bundle)

    monkeypatch.setattr(process, "_pickle_problem", fail_later)
    with pytest.raises(MidRunSerializationError, match="chunk 2"):
        process.run_chunks(spec, plan, [(0, 2), (2, 4)], env, None, gate, 2, None, stats)
    assert future.cancelled()
    assert env["ys"] == [0] * 4


def test_process_timeout_commits_only_the_completed_prefix_and_calls_the_handler(monkeypatch):
    env = {"xs": [1, 2, 3, 4], "ys": [0] * 4}
    spec, plan, gate, stats = dispatch_bundle(env)
    completed, pending = Future(), Future()
    submissions = []
    handled, recycled = [], []
    gate.on_timeout_handler = handled.append

    def submit(fn, *args):
        submissions.append(args)
        if len(submissions) == 1:
            completed.set_result(fn(*args))
            return completed
        return pending

    monkeypatch.setattr(process, "_ensure_pool", lambda workers: SimpleNamespace(submit=submit))
    monkeypatch.setattr(process, "_spawn_entry_safe", lambda: (True, ""))
    monkeypatch.setattr(process, "wait", lambda *args, **kwargs: ({completed}, {pending}))
    monkeypatch.setattr(process, "_recycle", lambda: recycled.append(True))
    with pytest.raises(ParallelTimeoutError, match="timeout") as caught:
        process.run_chunks(spec, plan, [(0, 2), (2, 4)], env, None, gate, 2, 0.0, stats)
    assert env["ys"] == [2, 4, 0, 0]
    assert handled == [caught.value]
    assert recycled == [True]
    assert pending.cancelled()
