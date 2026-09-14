from __future__ import annotations

import array
import atexit
import builtins
import os
import sys
import threading
import time
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple

from lucen.analysis.scanner import ClauseValue
from lucen.analysis.selector import BlockDecision, Eligibility, _strict_requests_hard
from lucen.codegen import ChunkArtifact
from lucen.execution import nested_guard, preflight
from lucen.execution.affinity import _apply_affinity
from lucen.execution.planning import _bounds, _plan_domain, _Record
from lucen.execution.runtime import (
    SKIP,
    assign_path,
    audit_disjoint_dict_slabs,
    commit_dict_slab,
    commit_list_slab,
    fold_contributions,
    resolve_path,
)
from lucen.support import config, costmodel
from lucen.support.errors import (
    MidRunSerializationError,
    ParallelTimeoutError,
    ParallelWriteConflictError,
    PreflightCheckError,
    UnprofitableParallelismError,
    raise_or_fallback,
    report_fallback,
)

_EXTRA_PARAMS = frozenset(
    {"_plx_errors", "_plx_clock", "_plx_deadline", "_plx_timeout_error", "_plx_progress"}
)

_pool: Optional[ThreadPoolExecutor] = None
_pool_lock = threading.Lock()
_memo_lock = threading.Lock()
_stats_lock = threading.Lock()
_memo: Dict[Tuple[str, int], Tuple[float, int, int]] = {}
# Keyed by (block, backend): the two backends scale for unrelated reasons - a
# thread on how much of the body leaves the GIL, a process on how many of the
# workers are cores that can run one at full speed - so neither measurement
# says anything about the other.
#
# The value is (fraction, uses, measured). Neither kind is permanent, because
# neither can be verified after the fact: a probe cannot know the machine was
# quiet while it ran, and an entry that never expires turns one bad sample into
# a block that is sequential for the life of the process. Both expire; the
# probe just gets a longer budget, having cost real work to obtain.
#
# A finished dispatch supersedes a probe rather than deferring to it. Both are
# now taken at the pool's worker count, but a probe times one slice under
# laboratory conditions while a dispatch ran the whole block under real ones,
# so once an observation exists the probe has served its purpose, which was to
# decide the first dispatch before any observation could exist.
_scaling: Dict[Tuple[Tuple[str, int], str], Tuple[float, int, bool]] = {}
# probes attempted per block, kept apart from the entry so a store cannot
# reset the retry budget that governs whether to probe again
_probes: Dict[Tuple[str, int], int] = {}
_collected: Dict[Tuple[str, int], List[Tuple[int, BaseException]]] = {}
_stats: Dict[Tuple[str, int], Dict[str, Any]] = {}

_MEMO_MAX_USES = 64
_MEMO_REGIME_FACTOR = 10
_SCALING_MAX_USES = 64
_PROBE_MAX_USES = 256

# One slice probe at a time per process. Two running together each time the
# other's threads as if they were the body's own poor scaling, and the answer
# they agree on is that neither body scales.
_probe_lock = threading.Lock()


def free_threaded() -> bool:
    probe = getattr(sys, "_is_gil_enabled", None)
    return probe is not None and not probe()


_MIN_RECURSION_HEADROOM = 100


def _recursion_headroom() -> int:
    depth = 2
    frame = sys._getframe(1)
    while frame is not None:
        depth += 1
        frame = frame.f_back
    return sys.getrecursionlimit() - depth


def _ensure_pool(size: int) -> ThreadPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ThreadPoolExecutor(max_workers=size, thread_name_prefix="lucen")
            atexit.register(shutdown)
        return _pool


def shutdown() -> None:
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.shutdown(wait=True)
            _pool = None


def get_collected_errors(key=None):
    if key is not None:
        return list(_collected.get(key, ()))
    return {k: list(v) for k, v in _collected.items()}


def get_block_stats() -> Dict[Tuple[str, int], Dict[str, Any]]:
    return {k: dict(v) for k, v in _stats.items()}


def reset_runtime_state() -> None:
    _memo.clear()
    _scaling.clear()
    _probes.clear()
    _collected.clear()
    _stats.clear()


@dataclass
class BlockSpec:
    filename: str
    line: int
    artifact: ChunkArtifact
    eligibility: Eligibility
    dag_divisor: Optional[int]
    reduction_ops: Dict[str, str]
    static_unprofitable: bool
    clauses: Dict[str, ClauseValue]
    skip_runtime_check: bool
    arg_names: Tuple[str, ...]
    grainsize: int
    called_paths: Tuple[str, ...]
    trusted_names: FrozenSet[str]
    _fns: Optional[Tuple[Callable, Callable]] = field(default=None, repr=False)

    @property
    def key(self) -> Tuple[str, int]:
        return (self.filename, self.line)

    def fns(self) -> Tuple[Callable, Callable]:
        if self._fns is None:
            self._fns = self.artifact.compile_pair()
        return self._fns


def make_spec(analysis, decision: BlockDecision, artifact: ChunkArtifact) -> BlockSpec:
    clauses = analysis.block.start.clauses
    special = (
        {"_plx_indices", "_plx_seq"}
        | _EXTRA_PARAMS
        | {p.param for p in artifact.slabs}
        | {p for r in artifact.reductions for p in r.site_params}
    )
    names = {p for p in artifact.params if p not in special}
    names |= {p for p in artifact.seq_params if p not in ("_plx_iter", "_plx_skip")}
    names |= {p.container.partition(".")[0] for p in artifact.slabs}
    names |= {r.scalar.partition(".")[0] for r in artifact.reductions}
    src = clauses.get("skip_runtime_check")
    grain = clauses.get("grainsize")
    if grain is not None:
        grainsize = grain.value if grain.kind == "literal" else grain.value.base.value
    else:
        grainsize = 1024
    return BlockSpec(
        filename=analysis.filename,
        line=analysis.block.start.lineno,
        artifact=artifact,
        eligibility=decision.eligibility,
        dag_divisor=decision.dag_divisor,
        reduction_ops=dict(decision.reduction_ops),
        static_unprofitable=decision.unprofitable,
        clauses=dict(clauses),
        skip_runtime_check=bool(src is not None and src.value is True),
        arg_names=tuple(sorted(names)),
        grainsize=grainsize,
        called_paths=tuple(sorted(analysis.called_paths)),
        trusted_names=frozenset(analysis.trusted_names),
    )


def _zero_stats(runs: int) -> Dict[str, Any]:
    return {
        "runs": runs,
        "parallel_runs": 0,
        "sequential_runs": 0,
        "chunks": 0,
        "workers": 0,
        "backend": "",
        "probe_ns": None,
        "duration_ns": 0,
        "fallback_runs": 0,
        "interrupted_runs": 0,
        "promoted_to_thread": False,
    }


def _fresh_stats() -> Dict[str, Any]:
    return _zero_stats(runs=1)


_STATS_SUMS = (
    "runs",
    "parallel_runs",
    "sequential_runs",
    "chunks",
    "fallback_runs",
    "interrupted_runs",
    "duration_ns",
)


# accumulate locally, merge once under the lock: concurrent same-block runs
# must not lose increments
def _merge_stats(key, local) -> None:
    with _stats_lock:
        agg = _stats.setdefault(key, _zero_stats(runs=0))
        for k in _STATS_SUMS:
            agg[k] += local[k]
        agg["workers"] = max(agg["workers"], local["workers"])
        agg["backend"] = local["backend"] or agg["backend"]
        agg["promoted_to_thread"] = agg["promoted_to_thread"] or local["promoted_to_thread"]
        if local["probe_ns"] is not None:
            agg["probe_ns"] = local["probe_ns"]


def execute(
    spec: BlockSpec,
    iterable,
    env: Dict[str, Any],
    module_globals: Optional[Dict[str, Any]] = None,
    force_backend: Optional[str] = None,
) -> Optional[tuple]:
    stats = _fresh_stats()
    t_start = time.perf_counter_ns()
    try:
        return _execute(spec, iterable, env, module_globals, force_backend, stats)
    finally:
        stats["duration_ns"] += time.perf_counter_ns() - t_start
        _merge_stats(spec.key, stats)


def _execute(spec, iterable, env, module_globals, force_backend, stats):
    plan = _plan_domain(spec.artifact, iterable)
    if plan.n == 0:
        return None

    if nested_guard.active():
        report_fallback(
            "nested parallel region: inner block runs SEQUENTIAL (spec 5.11)",
            file=spec.filename,
            line=spec.line,
            error="NestedParallelRegion",
        )
        return _run_twin(spec, plan, env, module_globals, stats)

    # dispatch and pickle depth must never blow a user-lowered limit the loop
    # body itself fits under; the twin adds only a few frames
    if _recursion_headroom() < _MIN_RECURSION_HEADROOM:
        report_fallback(
            f"recursion headroom below {_MIN_RECURSION_HEADROOM} frames "
            "(sys.setrecursionlimit); parallel machinery needs more, ran "
            "SEQUENTIAL",
            file=spec.filename,
            line=spec.line,
            error="RecursionHeadroom",
        )
        return _run_twin(spec, plan, env, module_globals, stats)

    gate = preflight.check(spec, env, module_globals)
    if not gate.ok:
        raise_or_fallback(gate.refusal)
        stats["fallback_runs"] += 1
        return _run_twin(spec, plan, env, module_globals, stats)

    backend = force_backend or _pick_backend(spec)
    if backend == "sequential":
        return _run_twin(spec, plan, env, module_globals, stats)

    workers, n_chunks = _sizing(spec, plan.n, backend)
    bounds = _bounds(plan.n, n_chunks)
    deadline = _deadline(spec)
    _apply_affinity(spec, workers)

    if spec.eligibility is Eligibility.EARLY_EXIT:
        from lucen.execution import early_exit

        return early_exit.execute_early_exit(
            spec, plan, env, module_globals, gate, workers, backend, stats
        )

    if spec.eligibility is Eligibility.WAVEFRONT:
        if backend == "process" and not _explicit_backend(spec):
            report_fallback(
                "recognized-DAG wavefront runs SEQUENTIAL by default (PROCESS "
                "per-level dispatch is slower; force backend=thread to run the "
                "wavefront on a free-threaded build, spec 5.6)",
                file=spec.filename,
                line=spec.line,
                error="WavefrontSequentialDefault",
            )
            return _run_twin(spec, plan, env, module_globals, stats)
        from lucen.execution import wavefront

        try:
            return wavefront.execute_wavefront(
                spec, plan, env, module_globals, gate, workers, backend, stats
            )
        except (PreflightCheckError, MidRunSerializationError) as exc:
            raise_or_fallback(exc)
            stats["fallback_runs"] += 1
            return _run_twin(spec, plan, env, module_globals, stats)

    # chunk 0 may already have run during the probe: a chunk-fn probe carries
    # its slab in probe_record, a twin probe wrote env in place
    probe_record: Optional[_Record] = None
    probed_end = 0
    t_ns: Optional[float] = None
    fraction: Optional[float] = None
    mode = _calibrate_mode(spec)
    if spec.static_unprofitable and mode != "false":
        _handle_unprofitable(spec, None, gate)
        return _run_twin(spec, plan, env, module_globals, stats)
    if mode in ("auto", "always"):
        t_ns = _memo_lookup(spec, plan.n) if mode == "auto" else None
        if t_ns is None:
            if _twin_probe_ok(spec):
                t_ns = _probe_twin(spec, plan, bounds[0], env, module_globals)
            else:
                probe_record, t_ns = _probe(spec, plan, bounds[0], env, module_globals, gate)
            probed_end = bounds[0][1]
            stats["probe_ns"] = t_ns
            if mode == "auto":
                with _memo_lock:
                    _memo[spec.key] = (t_ns, plan.n, 0)
            if probe_record is not None and probe_record.error is not None:
                _commit_records(spec, plan, [probe_record], env, module_globals, gate)
                raise probe_record.error
        # the slice probe splits the body across two threads, so what it
        # measures is a thread fraction whichever backend the block is on
        thread_fraction = _scaling_lookup(spec, "thread")
        # A reading below the floor is the one that costs something to be wrong
        # about: it is the difference between promoting and not. Re-probe a few
        # times before accepting it, and keep the best, so a body that does
        # scale is not held back by the first sample that landed badly.
        if _scaling_probe_ok(spec) and (
            thread_fraction is None
            or (
                thread_fraction < costmodel.GIL_THREAD_MIN_FRACTION
                and _probe_attempts(spec) < costmodel.SCALING_PROBE_RETRIES
            )
        ):
            measured = _measure_fraction(spec, plan, env, module_globals, gate, t_ns, workers)
            if measured is not None:
                thread_fraction = max(measured, thread_fraction or 0.0)
        if (
            force_backend is None
            and backend == "process"
            and free_threaded()
            and _explicit_backend(spec) is None
            and t_ns >= costmodel.FT_THREAD_MIN_NS
        ):
            backend = "thread"
        # A body that measurably yields the GIL scales on threads without paying
        # for a pickled round trip, which the shape-based routing (ADR 0013)
        # cannot see. Only a measurement promotes; an unmeasured body keeps the
        # process path it was routed to.
        #
        # This mirrors the free-threaded promotion above rather than compounding
        # it, so it is explicitly GIL-only. On a free-threaded build the rule
        # that matters is the one 0013 measured - shared-container contention,
        # not the GIL - and a body light enough to fall through that branch is
        # exactly the one that contention hurts most.
        elif (
            force_backend is None
            and backend == "process"
            and not free_threaded()
            and _explicit_backend(spec) is None
            and thread_fraction is not None
            and thread_fraction >= costmodel.GIL_THREAD_MIN_FRACTION
        ):
            backend = "thread"
            stats["promoted_to_thread"] = True
        fraction = thread_fraction if backend == "thread" else _scaling_lookup(spec, backend)
        remaining = plan.n - probed_end
        warmup = _warmup_charge(backend, workers, _prior_runs(spec))
        if not _profitable(spec, t_ns, remaining, workers, len(bounds), backend, fraction, warmup):
            _handle_unprofitable(spec, t_ns, gate, warmup)
            if probe_record is not None:
                _commit_records(spec, plan, [probe_record], env, module_globals, gate)
            return _run_twin(spec, plan, env, module_globals, stats, start=probed_end)

    if (
        spec.artifact.buffer_fast_path
        and backend == "thread"
        and _direct_write_ready(spec, env, module_globals)
    ):
        try:
            return _run_buffer_direct(
                spec,
                plan,
                env,
                module_globals,
                gate,
                workers,
                deadline,
                stats,
                probe_record,
                bounds,
                probed_end,
            )
        except PreflightCheckError as exc:
            # No workers: the direct path writes proven-disjoint, index-aligned
            # slots, so replaying the range sequentially rewrites the same values.
            raise_or_fallback(exc)
            stats["fallback_runs"] += 1
            return _run_twin(spec, plan, env, module_globals, stats, start=probed_end)

    rest = bounds[1:] if probed_end else bounds
    dispatched = plan.n - probed_end
    # a dispatch that also stands its pool up is timing the pool, not the body
    pool_warm = _backend_warm(backend)
    wall_start = time.perf_counter_ns()
    try:
        records, first_error = _run_chunk_set(
            spec, plan, rest, env, module_globals, gate, workers, backend, deadline, stats
        )
    except (PreflightCheckError, MidRunSerializationError) as exc:
        raise_or_fallback(exc)
        stats["fallback_runs"] += 1
        if probe_record is not None:
            _commit_records(spec, plan, [probe_record], env, module_globals, gate)
        return _run_twin(spec, plan, env, module_globals, stats, start=probed_end)
    # What the dispatch actually achieved is the cheapest scaling measurement
    # there is. For a thread it is the only one available for a body the slice
    # probe may not re-run (an in-place mutation, a reduction). For a process it
    # is the only one at all: the workers are separate interpreters, so nothing
    # measurable in this one predicts how many of them the host can really run
    # at once.
    wall = time.perf_counter_ns() - wall_start
    if pool_warm and first_error is None and t_ns is not None and wall > 0:
        observed = costmodel.parallel_fraction((t_ns * dispatched) / wall, workers)
        _scaling_store(spec, backend, observed, measured=False)
    if probe_record is not None:
        records = [probe_record] + records
    return _join(spec, plan, records, first_error, env, module_globals, gate, stats)


def _join(spec, plan, records, first_error, env, module_globals, gate, stats):
    records.sort(key=lambda r: r.idx)
    if first_error is not None:
        prefix = [r for r in records if r.idx <= first_error[0]]
        _commit_records(spec, plan, prefix, env, module_globals, gate)
        raise first_error[1]

    if not spec.skip_runtime_check:
        # selected up front rather than skipped inside the loop: skipping relies
        # on no dict plan following a non-dict one, which is codegen's emission
        # order and not something this audit should depend on
        for slab_plan in [p for p in spec.artifact.slabs if p.kind == "dict"]:
            container = resolve_path(env, slab_plan.container)
            bound = len(container) if isinstance(container, list) else None
            overlap = audit_disjoint_dict_slabs(
                [r.slabs[slab_plan.param] for r in records], index_bound=bound
            )
            if overlap is not None:
                conflict = ParallelWriteConflictError(
                    f"chunks wrote '{slab_plan.container}[{overlap!r}]' more "
                    "than once; discarding the parallel attempt and re-running "
                    "sequentially",
                    file=spec.filename,
                    line=spec.line,
                )
                if _fallback_override(spec, "conflict") == "hard":
                    raise conflict
                record = raise_or_fallback(conflict)
                if gate.on_fallback_handler is not None:
                    gate.on_fallback_handler(record)
                stats["fallback_runs"] += 1
                return _run_twin(spec, plan, env, module_globals, stats)

    _commit_records(spec, plan, records, env, module_globals, gate)
    _flush_collected(spec, records, gate)
    _emit_progress(spec, gate, records, plan.n, base_completed=0)
    stats["parallel_runs"] += 1
    stats["chunks"] += len(records)
    return _rebind(spec, plan, env, module_globals)


class _ChunkFailure(Exception):
    def __init__(self, record: "_Record"):
        super().__init__()
        self.record = record


def _run_chunk_set(
    spec, plan, bounds, env, module_globals, gate, workers, backend, deadline, stats
):
    if backend == "process":
        from lucen.execution import process_backend

        return process_backend.run_chunks(
            spec, plan, bounds, env, module_globals, gate, workers, deadline, stats
        )
    pool = _ensure_pool(max(workers, os.cpu_count() or 4))
    stats["workers"] = max(stats["workers"], min(workers, len(bounds)))
    stats["backend"] = "thread"
    chunk_fn, _ = spec.fns()
    fail_fast = (
        gate.on_error_handler is None
        and gate.max_errors is None
        and not spec.artifact.collect_errors
    )
    budget = threading.Semaphore(workers)

    def job(idx: int, a: int, b: int) -> _Record:
        record = _new_record(spec, plan, idx, a, b)
        args = _chunk_args(spec, plan, record, env, module_globals, gate, deadline)
        with budget, nested_guard.dispatch_scope():
            try:
                chunk_fn(*args)
            except BaseException as exc:  # noqa: BLE001 - rethrown at join
                record.error = exc
        if record.error is not None and fail_fast:
            raise _ChunkFailure(record)
        return record

    futures = _submit_all(pool, job, list(enumerate(bounds, start=1)), spec)
    timeout_s = max(0.0, deadline - time.monotonic()) if deadline is not None else None
    try:
        done, not_done = wait(futures, timeout=timeout_s, return_when=FIRST_EXCEPTION)
    except BaseException:
        # Only the completed prefix is committed: an interrupted sequential run
        # leaves a prefix, never a scattered subset of the iterations.
        _abandon(spec, plan, futures, env, module_globals, gate, stats)
        raise

    # return_when=FIRST_EXCEPTION returns early only on a raise or all-complete;
    # a non-empty not_done with nothing raised therefore means the wait elapsed,
    # which is the timeout. Deciding on that (rather than re-reading the clock
    # against the deadline the wait just reached) removes a scheduler-jitter race.
    raised = any(f.exception() is not None for f in done)
    if not_done and deadline is not None and not raised:
        for fut in not_done:
            fut.cancel()
        finished, _ = wait([f for f in not_done if not f.cancelled()])
        records = sorted(
            (_record_of(f) for f in done | finished if not f.cancelled()), key=lambda r: r.idx
        )
        _commit_records(spec, plan, _contiguous_prefix(records), env, module_globals, gate)
        exc = ParallelTimeoutError(
            "block exceeded its timeout= bound (cooperative on THREAD: "
            "running chunks finished first)",
            file=spec.filename,
            line=spec.line,
        )
        if gate.on_timeout_handler is not None:
            gate.on_timeout_handler(exc)
        raise exc

    if not_done:
        for fut in not_done:
            fut.cancel()
        finished, _ = wait([f for f in not_done if not f.cancelled()])
        done |= finished

    records = [_record_of(f) for f in done if not f.cancelled()]
    first_error = None
    errored = sorted((r for r in records if r.error is not None), key=lambda r: r.idx)
    if errored:
        first_error = (errored[0].idx, errored[0].error)

    if gate.max_errors is not None and first_error is None:
        total = sum(len(r.errors) for r in records)
        if total > gate.max_errors:
            report_fallback(
                f"on_error collect exceeded max_errors={gate.max_errors}",
                file=spec.filename,
                line=spec.line,
                error="MaxErrorsExceeded",
            )
    return records, first_error


def _record_of(future) -> "_Record":
    try:
        return future.result()
    except _ChunkFailure as failure:
        return failure.record


def _new_record(spec, plan, idx, a, b) -> _Record:
    slabs = {}
    for slab_plan in spec.artifact.slabs:
        slabs[slab_plan.param] = [SKIP] * (b - a) if slab_plan.kind == "list" else {}
    sites = {p: [SKIP] * (b - a) for r in spec.artifact.reductions for p in r.site_params}
    return _Record(idx, a, b, slabs, sites, errors=[])


def _chunk_args(spec, plan, record, env, module_globals, gate, deadline):
    return [
        _one_arg(p, spec, plan, record, env, module_globals, gate, deadline)
        for p in spec.artifact.params
    ]


def _one_arg(p, spec, plan, record, env, module_globals, gate, deadline):
    if p == "_plx_indices":
        return plan.indices(record.a, record.b)
    if p == "_plx_seq":
        return plan.seq
    if p in record.slabs:
        return record.slabs[p]
    if p in record.sites:
        return record.sites[p]
    if p == "_plx_errors":
        return record.errors
    if p == "_plx_clock":
        return time.monotonic
    if p == "_plx_deadline":
        return deadline if deadline is not None else float("inf")
    if p == "_plx_timeout_error":
        return ParallelTimeoutError(
            "per-iteration timeout= deadline exceeded", file=spec.filename, line=spec.line
        )
    if p == "_plx_progress":
        return gate.progress_cb or (lambda _i: None)
    return _value_of(p, env, module_globals)


def _commit_records(spec, plan, records, env, module_globals, gate) -> None:
    for record in sorted(records, key=lambda r: r.idx):
        for slab_plan in spec.artifact.slabs:
            container = resolve_path(env, slab_plan.container)
            slab = record.slabs[slab_plan.param]
            if slab_plan.kind == "list":
                commit_list_slab(container, plan.indices(record.a, record.b), slab)
            else:
                commit_dict_slab(container, slab)
        for red in spec.artifact.reductions:
            current = resolve_path(env, red.scalar)
            op = gate.reduce_fn if red.op == "custom" and gate.reduce_fn else red.op
            current = fold_contributions(current, [record.sites[p] for p in red.site_params], op)
            assign_path(env, red.scalar, current)


def _flush_collected(spec, records, gate) -> None:
    if not spec.artifact.collect_errors:
        return
    merged: List[Tuple[int, BaseException]] = []
    for record in sorted(records, key=lambda r: r.idx):
        merged.extend(record.errors)
    _collected[spec.key] = merged
    if gate.on_error_handler is not None:
        for index, exc in merged:
            gate.on_error_handler(index, exc)


def _rebind(spec, plan, env, module_globals) -> tuple:
    artifact = spec.artifact
    ns: Dict[str, Any] = {"_v": plan.last_element()}
    exec(f"{artifact.target_source} = _v", {}, ns)
    values = [ns[t] for t in artifact.loop_targets]
    for red in artifact.reductions:
        if "." not in red.scalar:
            values.append(env[red.scalar])
    return tuple(values)


_BUFFER_TYPES: Tuple[type, ...] = (array.array, bytearray, memoryview)


def _direct_write_ready(spec, env, module_globals) -> bool:
    for slab_plan in spec.artifact.slabs:
        try:
            container = resolve_path(env, slab_plan.container)
        except (KeyError, AttributeError):
            return False
        if not (type(container) is list or isinstance(container, _BUFFER_TYPES)):
            return False
    return True


def _run_buffer_direct(
    spec,
    plan,
    env,
    module_globals,
    gate,
    workers,
    deadline,
    stats,
    probe_record,
    bounds,
    probed_end,
) -> Optional[tuple]:
    _, seq_fn = spec.fns()
    pool = _ensure_pool(max(workers, os.cpu_count() or 4))
    stats["backend"] = "thread"
    stats["workers"] = max(stats["workers"], min(workers, len(bounds)))
    budget = threading.Semaphore(workers)
    start = probed_end

    if probe_record is not None:
        _commit_records(spec, plan, [probe_record], env, module_globals, gate)

    def job(a: int, b: int) -> None:
        args = []
        for p in spec.artifact.seq_params:
            if p == "_plx_iter":
                args.append(plan.sub_iter(a, b))
            elif p == "_plx_skip":
                args.append(SKIP)
            else:
                args.append(_value_of(p, env, module_globals))
        with budget, nested_guard.dispatch_scope():
            seq_fn(*args)

    # start is either 0 or a chunk boundary the probe consumed whole, so dropping
    # the chunks it already wrote leaves the rest aligned; no chunk straddles it
    work = [(a, b) for a, b in bounds if b > start]
    futures = _submit_all(pool, lambda _idx, a, b: job(a, b), list(enumerate(work)), spec)
    try:
        for fut in futures:
            exc = fut.exception()
            if exc is not None:
                raise exc
    except BaseException:
        # This path writes straight into the caller's containers, so there is no
        # slab to withhold; draining is what stops a worker writing into them
        # after the interrupt has unwound the caller.
        _drain(futures)
        stats["interrupted_runs"] += 1
        raise
    stats["parallel_runs"] += 1
    stats["chunks"] += len(work)
    return _rebind(spec, plan, env, module_globals)


def _run_twin(spec, plan, env, module_globals, stats, start=0) -> Optional[tuple]:
    stats["sequential_runs"] += 1
    stats["backend"] = stats["backend"] or "sequential"
    _, seq_fn = spec.fns()
    args = []
    for p in spec.artifact.seq_params:
        if p == "_plx_iter":
            args.append(plan.remaining_iter(start))
        elif p == "_plx_skip":
            args.append(SKIP)
        else:
            args.append(_value_of(p, env, module_globals))
    result = seq_fn(*args)
    if result is None:
        return None
    values = list(result)
    n_targets = len(spec.artifact.loop_targets)
    if start > 0 and values and values[0] is SKIP:
        ns: Dict[str, Any] = {"_v": plan.last_element()}
        exec(f"{spec.artifact.target_source} = _v", {}, ns)
        values[:n_targets] = [ns[t] for t in spec.artifact.loop_targets]
    for offset, red in enumerate(r for r in spec.artifact.reductions if "." not in r.scalar):
        env[red.scalar] = values[n_targets + offset]
    return tuple(values)


def _probe(spec, plan, first_bounds, env, module_globals, gate):
    a, b = first_bounds
    record = _new_record(spec, plan, 0, a, b)
    args = _chunk_args(spec, plan, record, env, module_globals, gate, None)
    chunk_fn, _ = spec.fns()
    t0 = time.perf_counter_ns()
    try:
        chunk_fn(*args)
    except BaseException as exc:  # noqa: BLE001 - sequential-prefix semantics
        record.error = exc
    elapsed = time.perf_counter_ns() - t0
    return record, elapsed / max(b - a, 1)


# reductions are excluded: their twin returns the accumulator instead of
# writing output in place
def _twin_probe_ok(spec) -> bool:
    artifact = spec.artifact
    return not artifact.reductions and all(p.kind != "dict" for p in artifact.slabs)


def _probe_twin(spec, plan, first_bounds, env, module_globals):
    a, b = first_bounds
    _, seq_fn = spec.fns()
    args = []
    for p in spec.artifact.seq_params:
        if p == "_plx_iter":
            args.append(plan.sub_iter(a, b))
        elif p == "_plx_skip":
            args.append(SKIP)
        else:
            args.append(_value_of(p, env, module_globals))
    t0 = time.perf_counter_ns()
    seq_fn(*args)
    elapsed = time.perf_counter_ns() - t0
    return elapsed / max(b - a, 1)


def _memo_lookup(spec, n: int) -> Optional[float]:
    with _memo_lock:
        entry = _memo.get(spec.key)
        if entry is None:
            return None
        t_ns, seen_n, uses = entry
        if uses >= _MEMO_MAX_USES:
            return None
        if seen_n and (n > seen_n * _MEMO_REGIME_FACTOR or seen_n > n * _MEMO_REGIME_FACTOR):
            return None
        _memo[spec.key] = (t_ns, seen_n, uses + 1)
        return t_ns


# Re-running a slice of the body is observable unless the body is a dense map
# whose writes land in a throwaway slab: no reduction to double-count, no
# in-place mutation to repeat, and a purity proof that was never waived.
def _scaling_probe_ok(spec) -> bool:
    artifact = spec.artifact
    return (
        artifact.dense
        and not artifact.reductions
        and not artifact.inplace_mutation
        and not artifact.collect_errors
        and not artifact.per_task_deadline
        and not artifact.progress_per_task
        and not artifact.early_exit
        and all(p.kind != "dict" for p in artifact.slabs)
        and "trust" not in spec.clauses
        and not spec.trusted_names
    )


def _scaling_lookup(spec, backend: str) -> Optional[float]:
    key = (spec.key, backend)
    with _memo_lock:
        entry = _scaling.get(key)
        if entry is None:
            return None
        fraction, uses, measured = entry
        budget = _PROBE_MAX_USES if measured else _SCALING_MAX_USES
        if uses >= budget:
            del _scaling[key]
            return None
        _scaling[key] = (fraction, uses + 1, measured)
        return fraction


def _probe_attempts(spec) -> int:
    """How many times this block has been probed, ever.

    Counted apart from the entry's use count, which resets on every store: a
    retry budget read from something that resets when the retry stores its
    result is not a budget at all, and the probe re-runs on every execution
    for the life of the block.
    """
    with _memo_lock:
        return _probes.get(spec.key, 0)


def _scaling_store(spec, backend: str, fraction: float, measured: bool) -> None:
    key = (spec.key, backend)
    with _memo_lock:
        entry = _scaling.get(key)
        if entry is not None and not entry[2] and not measured:
            # smooth the inferred estimate: one dispatch carries scheduler noise
            fraction = (entry[0] + fraction) / 2.0
        elif entry is not None and entry[2] and measured:
            # Keep the best probe, not the latest. Anything else running on the
            # machine can only make a slice look like it scales worse than it
            # does, never better, so of two readings of the same body the higher
            # one is the less contaminated. Taking the latest instead lets one
            # unlucky sample decide, which is what a probe stored for hundreds
            # of executions must not do.
            fraction = max(entry[0], fraction)
        _scaling[key] = (fraction, 0, measured)


def _warm_workers(pool, count: int) -> None:
    """Force `count` worker threads to exist before anything is timed.

    A pool starts its threads on demand, so the first probe chunks would
    otherwise be charged for spawning the threads that run the later ones - and
    the wider the fan-out, the more of the measurement that spawning would be.
    """
    barrier = threading.Barrier(count + 1, timeout=1.0)
    for _ in range(count):
        pool.submit(barrier.wait)
    try:
        barrier.wait()
    except threading.BrokenBarrierError:  # a saturated pool is not worth waiting on
        barrier.abort()


def _measure_fraction(
    spec, plan, env, module_globals, gate, t_ns: float, workers: int
) -> Optional[float]:
    """Time a slice of the body on one worker and again on `workers`.

    On the worker count the dispatch will actually use, not on two. Amdahl's law
    will happily carry a two-worker reading up to twelve, but the machine will
    not: a measured process dispatch reached 5.78x where the same arithmetic
    from a clean two-worker reading implies 10.46x, because the eleven other
    "workers" include SMT siblings worth a fraction of a core and E-cores worth
    less. Splitting the same slice the way the dispatch will split it prices
    that in instead of projecting past it.

    The slice is sized so its serial run dwarfs the dispatches it is compared
    against, and every run writes into records that are discarded, so the
    measurement costs duplicated work and changes nothing.
    """
    total_ns = t_ns * plan.n
    if total_ns < costmodel.SCALING_PROBE_MIN_WORK_NS:
        return None
    fanout = max(2, min(workers, os.cpu_count() or 4))
    # each worker gets a share worth dispatching to, so the reading is the body
    # scaling and not the cost of handing the work over
    per_worker = costmodel.SCALING_PROBE_PER_WORKER_NS / max(t_ns, 1.0)
    width = min(int(max(per_worker * fanout, fanout)), plan.n // 2)
    if width < fanout or width * t_ns < costmodel.SCALING_PROBE_MIN_SLICE_NS:
        return None
    # one worker's share as a baseline plus the fanned-out samples, all of it
    # duplicated work the block pays for once
    cost_ns = width * t_ns * (1.0 + costmodel.SCALING_PROBE_SAMPLES) / fanout
    if cost_ns * costmodel.SCALING_PROBE_MAX_SHARE > total_ns:
        return None
    chunk_fn, _ = spec.fns()

    def run(a: int, b: int) -> None:
        record = _new_record(spec, plan, 0, a, b)
        args = _chunk_args(spec, plan, record, env, module_globals, gate, None)
        with nested_guard.dispatch_scope():
            chunk_fn(*args)

    edges = [(width * i) // fanout for i in range(fanout + 1)]
    slices = [(edges[i], edges[i + 1]) for i in range(fanout) if edges[i + 1] > edges[i]]
    parallel: Optional[int] = None
    # A probe running beside another probe times the other one's threads and
    # reads it as this body failing to scale. Skip rather than queue: the block
    # is no worse off than before it asked, and the observation path still
    # answers for it once a dispatch finishes.
    if not _probe_lock.acquire(blocking=False):
        return None
    with _memo_lock:
        _probes[spec.key] = _probes.get(spec.key, 0) + 1
    try:
        pool = _ensure_pool(max(fanout, os.cpu_count() or 4))
        _warm_workers(pool, len(slices))
        # One worker's share, scaled, rather than the whole slice. The serial
        # pass was the largest single part of the probe and most of it was
        # redundant: what the comparison needs is a per-iteration cost on the
        # same code path, not a second full traversal. The calibration probe's
        # t_ns cannot stand in for it - measured against the sequential twin, it
        # runs 7 to 10 per cent dearer than the chunk function on the bodies
        # that reach here, and crediting the parallel run with that difference
        # would inflate the speedup in exactly the direction this machinery
        # exists to stop.
        # The reading runs optimistic on a memory-bound body - 0.78 against a
        # true 0.65 on the benchmark's GIL-releasing map - and cache warmth is
        # not why: an untimed fanned-out pass before this baseline, to equalise
        # it, moved the median by less than the run-to-run spread. The cause is
        # residency, not warmth. A slice sized to take a few milliseconds fits
        # in cache where the block it stands for does not, so it scales better
        # than the block will. That is inherent to probing a slice, and it is
        # why a finished dispatch supersedes the probe: the observation is taken
        # on the whole block, at the real worker count, against real bandwidth.
        baseline_width = max(width // fanout, 2)
        t0 = time.perf_counter_ns()
        run(0, baseline_width)
        serial = ((time.perf_counter_ns() - t0) / baseline_width) * width
        # A fanned-out run is only as fast as its slowest worker, so any thread
        # that loses its slice to a scheduler hiccup drags the whole reading
        # down. Interference can only ever make the run slower, so the fastest
        # sample is the one least contaminated - and with a dozen workers there
        # is a dozen times the chance of catching one.
        for _ in range(costmodel.SCALING_PROBE_SAMPLES):
            t0 = time.perf_counter_ns()
            futures = [pool.submit(run, a, b) for a, b in slices]
            wait(futures)
            elapsed = time.perf_counter_ns() - t0
            if any(f.exception() is not None for f in futures):
                return None
            parallel = elapsed if parallel is None else min(parallel, elapsed)
    except BaseException:  # noqa: BLE001 - a raising body is not a scaling question
        return None
    finally:
        _probe_lock.release()
    if not parallel or parallel <= 0:
        return None
    speedup = serial / parallel
    # The slice is sized so its serial run dwarfs the two dispatches it is timed
    # against, so even a body that never yields the GIL comes back at roughly
    # 1.0. A reading far below that is not this body refusing to scale, it is
    # something else on the machine, and recording it would pin the block on
    # evidence about an unrelated process.
    if speedup < costmodel.SCALING_MIN_CREDIBLE_SPEEDUP:
        return None
    fraction = costmodel.parallel_fraction(speedup, len(slices))
    _scaling_store(spec, "thread", fraction, measured=True)
    return fraction


def _backend_warm(backend: str) -> bool:
    if backend == "process":
        from lucen.execution import process_backend

        return process_backend.pool_is_up()
    return _pool is not None


def _prior_runs(spec) -> int:
    with _stats_lock:
        agg = _stats.get(spec.key)
        return agg["runs"] if agg else 0


# The pool is built by the first dispatch that needs it, so that dispatch pays
# every worker's interpreter start and re-import; a later block finds the pool
# standing and pays nothing. Hence a conditional charge rather than a constant in
# the overhead model - and an amortised one, because the pool outlives the
# execution that builds it. Charging one execution the whole cost declines the
# block, which means the pool is never built, which means the next execution is
# charged again: a block that would repay the pool in three runs would never get
# to the third. Dividing by the runs seen so far lets a hot block cross over
# while a block that runs once is still told the truth.
def _warmup_charge(backend: str, workers: int, prior_runs: int) -> float:
    if backend != "process":
        return 0.0
    from lucen.execution import process_backend

    if process_backend.pool_is_up():
        return 0.0
    return process_backend.warmup_ns(workers) / (prior_runs + 1)


def _profitable(
    spec,
    t_ns: float,
    remaining: int,
    workers: int,
    n_chunks: int,
    backend: str,
    fraction: Optional[float] = None,
    warmup: float = 0.0,
) -> bool:
    if remaining <= 0:
        return False
    min_gain = 1.0
    calibrate = spec.clauses.get("calibrate")
    if calibrate is not None and calibrate.kind == "call":
        min_gain = float(calibrate.value.kwargs["min_gain"].value)
    gain = t_ns * remaining * costmodel.scaling_factor(workers, fraction)
    overhead = costmodel.overhead_ns(n_chunks, remaining, thread=(backend == "thread")) + warmup
    return gain > overhead * min_gain


def _handle_unprofitable(spec, t_ns: Optional[float], gate=None, warmup: float = 0.0) -> None:
    if t_ns is None:
        message = (
            "statically predicted to lose to dispatch overhead; ran "
            "SEQUENTIAL (calibrate=false overrides, spec 5.17)"
        )
    else:
        # naming the pool separately matters: without it the same block looks
        # like it changed its mind for no reason once a pool is standing
        pool = f", including ~{warmup / 1e6:.0f} ms to start the process pool" if warmup else ""
        message = (
            f"measured ~{t_ns:.0f} ns/iteration loses to dispatch "
            f"overhead{pool}; ran SEQUENTIAL (calibrate=false overrides, spec 5.17)"
        )
    if (
        _strict_requests_hard(spec.clauses.get("strict"), "unprofitable")
        or _fallback_override(spec, "unprofitable") == "hard"
    ):
        raise UnprofitableParallelismError(message, file=spec.filename, line=spec.line)
    record = report_fallback(
        message, file=spec.filename, line=spec.line, error="PARALLEL_UNPROFITABLE"
    )
    if gate is not None and gate.on_fallback_handler is not None:
        gate.on_fallback_handler(record)


def _fallback_override(spec, reason_key: str) -> Optional[str]:
    cv = spec.clauses.get("on_fallback")
    if cv is None:
        return None
    if cv.kind == "name":
        return cv.value
    base = cv.value.base.value
    if base == "custom":
        return None
    allow = cv.value.kwargs.get("allow")
    if allow is not None and reason_key in {item.value for item in allow.value}:
        return "report"
    return base


def _emit_progress(spec, gate, records, total: int, base_completed: int) -> None:
    cv = spec.clauses.get("progress")
    if cv is None or spec.artifact.progress_per_task:
        return
    completed = base_completed
    for record in sorted(records, key=lambda r: r.idx):
        completed += record.b - record.a
        if gate is not None and gate.progress_cb is not None:
            gate.progress_cb(completed, total)
        elif cv.kind == "literal" and cv.value is True:
            print(
                f"lucen: {spec.filename}:{spec.line}: {completed}/{total} iterations",
                file=sys.stderr,
            )


def _explicit_backend(spec) -> Optional[str]:
    backend = spec.clauses.get("backend")
    if backend is None:
        return None
    base = backend.value if backend.kind == "name" else backend.value.base.value
    return base if base in ("thread", "process", "sequential") else None


def _pick_backend(spec) -> str:
    backend = spec.clauses.get("backend")
    if backend is not None:
        base = backend.value if backend.kind == "name" else backend.value.base.value
        if base in ("thread", "process", "sequential"):
            return base
    if spec.artifact.inplace_mutation:
        return "thread"
    # nothing to ship back: effects are by reference, a process copy loses them
    if not spec.artifact.slabs and not spec.artifact.reductions:
        return "thread"
    # unsliceable structured reads would ship the whole container per chunk
    if spec.artifact.structured_payload and not spec.artifact.sliceable:
        return "thread"
    return "process"


def _sizing(spec, n: int, backend: str) -> Tuple[int, int]:
    cfg = config.active()
    workers = None
    chunks = None
    backend_cv = spec.clauses.get("backend")
    if backend_cv is not None and backend_cv.kind == "call":
        kwargs = backend_cv.value.kwargs
        if "pool_size" in kwargs:
            workers = kwargs["pool_size"].value
        if "chunks" in kwargs:
            chunks = kwargs["chunks"].value or None
    if workers is None:
        workers = cfg.default_for("pool_size") or (os.cpu_count() or 4)
    ceiling = cfg.max_processes_per_block if backend == "process" else cfg.max_threads_per_block
    workers = config.clamp(workers, ceiling, "pool_size", spec.filename, spec.line)
    if chunks is None:
        per_worker = (
            costmodel.PROCESS_CHUNKS_PER_WORKER
            if backend == "process"
            else costmodel.CHUNKS_PER_WORKER
        )
        chunks = cfg.default_for("chunks") or per_worker * workers
    return workers, min(chunks, n)


def _deadline(spec) -> Optional[float]:
    timeout = spec.clauses.get("timeout")
    if timeout is None:
        return None
    seconds = timeout.value if timeout.kind == "literal" else timeout.value.base.value
    cfg = config.active()
    if cfg.max_timeout_seconds is not None and seconds > cfg.max_timeout_seconds:
        seconds = config.clamp(
            seconds, cfg.max_timeout_seconds, "timeout", spec.filename, spec.line
        )
    return time.monotonic() + float(seconds)


def _calibrate_mode(spec) -> str:
    cv = spec.clauses.get("calibrate")
    if cv is None:
        mode = config.active().default_for("calibrate") or "auto"
        return str(mode)
    if cv.kind == "literal":
        return "false" if cv.value is False else "auto"
    if cv.kind == "name":
        return cv.value
    return "auto"


def _submit_all(pool, job, items, spec) -> list:
    """Submit every chunk, surfacing worker exhaustion before any chunk runs.

    Pools hand out workers lazily, so a thread ceiling shows up as a failed
    submit partway in; refusing the whole attempt keeps the caller sequential.
    """
    futures: list = []
    try:
        for idx, (a, b) in items:
            futures.append(pool.submit(job, idx, a, b))
    except (RuntimeError, OSError) as exc:
        _drain(futures)
        raise PreflightCheckError(
            f"could not start a worker for every chunk ({type(exc).__name__}: {exc}); "
            "ran SEQUENTIAL",
            file=spec.filename,
            line=spec.line,
        ) from exc
    return futures


def _drain(futures) -> list:
    """Cancel what has not started and let running chunks finish.

    Unwinding with workers still live leaves them writing into caller containers.
    """
    for fut in futures:
        fut.cancel()
    live = [f for f in futures if not f.cancelled()]
    if live:
        wait(live)
    return live


def _abandon(spec, plan, futures, env, module_globals, gate, stats) -> None:
    """Tear down an interrupted parallel run and commit what legitimately ran."""
    live = _drain(futures)
    records = sorted(
        (_record_of(f) for f in live if f.done() and f.exception() is None), key=lambda r: r.idx
    )
    prefix = _contiguous_prefix(records)
    if prefix:
        _commit_records(spec, plan, prefix, env, module_globals, gate)
    stats["interrupted_runs"] += 1


def _contiguous_prefix(records: List[_Record]) -> List[_Record]:
    prefix: List[_Record] = []
    expected = records[0].idx if records else 0
    for record in records:
        if record.idx != expected or record.error is not None:
            break
        prefix.append(record)
        expected += 1
    return prefix


def _value_of(name: str, env: Dict[str, Any], module_globals: Optional[Dict[str, Any]]) -> Any:
    if name in env:
        return env[name]
    if module_globals and name in module_globals:
        return module_globals[name]
    return getattr(builtins, name)
