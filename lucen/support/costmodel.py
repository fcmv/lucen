from __future__ import annotations

import ast
import os
from typing import Optional

from lucen.analysis.analyzer import _const_int

_NODE_WEIGHTS_NS = {
    ast.Call: 500,
    ast.Subscript: 40,
    ast.Attribute: 20,
    ast.BinOp: 25,
    ast.Compare: 25,
    ast.BoolOp: 10,
    ast.UnaryOp: 10,
    ast.Name: 5,
    ast.Constant: 2,
}

THREAD_DISPATCH_NS = 20_000
COMMIT_PER_ELEMENT_NS = 10
CHUNKS_PER_WORKER = 4
PROCESS_CHUNKS_PER_WORKER = 2
PRESCREEN_MARGIN = 10

PROCESS_DISPATCH_NS = 200_000
PROCESS_PER_ELEMENT_NS = 200

FT_THREAD_MIN_NS = 10_000

# Slice-probe shape (spec 5.17). Sized per worker rather than in total: split a
# fixed slice across the pool and each worker gets a sliver that costs more to
# hand over than to run.
SCALING_PROBE_PER_WORKER_NS = 1_000_000
SCALING_PROBE_MIN_SLICE_NS = 2_000_000
SCALING_PROBE_MIN_WORK_NS = 100_000_000
# Probe cost ceiling, as a divisor of the block's own work. A quarter, not an
# eighth: tighter than this and it declines to measure on the first execution,
# which is the only one that needs it.
SCALING_PROBE_MAX_SHARE = 4
SCALING_PROBE_SAMPLES = 5
SCALING_PROBE_RETRIES = 3
GIL_THREAD_MIN_FRACTION = 0.5
# Below this the slice came back slower than running it on one worker, which it
# cannot honestly do: the machine had other tenants and the reading is theirs.
SCALING_MIN_CREDIBLE_SPEEDUP = 0.8


# Standing the pool up costs an interpreter start and a re-import per worker:
# ~470ms for 12 on spawn, against ~43ms of modelled dispatch overhead. The seed
# under-charges deliberately, since the dispatch that needs it cannot yet have
# measured anything, and is replaced once this process has built a pool.
SPAWN_WARMUP_BASE_NS = 120_000_000
SPAWN_WARMUP_PER_WORKER_NS = 20_000_000
# Fork copies page tables instead of starting interpreters. Not measurable on a
# spawn platform, so this stays an estimate until the CI matrix confirms it.
FORK_WARMUP_BASE_NS = 3_000_000
FORK_WARMUP_PER_WORKER_NS = 1_000_000


def warmup_seed_ns(workers: int, spawn: bool) -> float:
    if spawn:
        return SPAWN_WARMUP_BASE_NS + SPAWN_WARMUP_PER_WORKER_NS * max(workers, 1)
    return FORK_WARMUP_BASE_NS + FORK_WARMUP_PER_WORKER_NS * max(workers, 1)


def overhead_ns(chunks: int, elements: int, thread: bool) -> float:
    if thread:
        return chunks * THREAD_DISPATCH_NS + elements * COMMIT_PER_ELEMENT_NS
    return chunks * PROCESS_DISPATCH_NS + elements * PROCESS_PER_ELEMENT_NS


def parallel_fraction(speedup: float, workers: int) -> float:
    """The Amdahl parallel fraction implied by an observed speedup."""
    w = max(workers, 1)
    if w < 2:
        return 0.0
    s = min(max(speedup, 1.0), float(w))
    return (w * (s - 1.0)) / (s * (w - 1.0))


def scaling_factor(workers: int, fraction: Optional[float]) -> float:
    """The share of serial time that `workers` workers remove.

    An unmeasured body keeps the free-scaling assumption the model has always
    made. A measured one is held to Amdahl's law at its measured fraction, so a
    body that never yields the GIL projects no gain at all rather than the
    worker count.

    `workers` is a count of workers, not of cores that can each run one at full
    speed. On a hybrid or SMT part it is routinely the larger number, which is
    why an unmeasured body is optimistic here and a measured one is not.
    """
    w = max(workers, 1)
    if fraction is None:
        return 1.0 - 1.0 / w
    speedup = 1.0 / ((1.0 - fraction) + fraction / w)
    return 1.0 - 1.0 / speedup


def estimate_iteration_ns(for_node: ast.For) -> int:
    total = 0
    for stmt in for_node.body:
        for node in ast.walk(stmt):
            total += _NODE_WEIGHTS_NS.get(type(node), 0)
    return max(total, 1)


def static_iteration_count(for_node: ast.For) -> Optional[int]:
    it = for_node.iter
    if not (
        isinstance(it, ast.Call)
        and isinstance(it.func, ast.Name)
        and it.func.id == "range"
        and not it.keywords
        and 1 <= len(it.args) <= 3
    ):
        return None
    args = [_const_int(a) for a in it.args]
    if any(a is None for a in args):
        return None
    try:
        return len(range(*[a for a in args if a is not None]))
    except (TypeError, ValueError):
        return None


def statically_unprofitable(
    iteration_ns: int, iterations: int, workers: Optional[int] = None
) -> bool:
    workers = workers or os.cpu_count() or 4
    chunks = min(PROCESS_CHUNKS_PER_WORKER * workers, max(iterations, 1))
    gain = iteration_ns * iterations * (1.0 - 1.0 / max(workers, 2))
    overhead = overhead_ns(chunks, iterations, thread=False)
    return gain * PRESCREEN_MARGIN < overhead
