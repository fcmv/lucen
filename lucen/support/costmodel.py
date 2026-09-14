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

# A body holding the GIL for its whole run gains nothing from thread workers,
# however many are dispatched. The share of the body that runs outside the GIL
# is not knowable from the source, so it is measured (spec 5.17) and only then
# allowed to raise the projected speedup above one.
# Sized per worker, not in total. A slice sized in total and then split across
# the pool gives each worker a sliver: at 61 us an iteration a 4 ms slice is 65
# iterations, which is 5 per worker across twelve, and submitting the tasks then
# costs more than running them. The probe read 1.19x on a body the dispatch
# takes to 3.12x - pessimism as damaging as the optimism it replaced.
SCALING_PROBE_PER_WORKER_NS = 1_000_000
SCALING_PROBE_MIN_SLICE_NS = 2_000_000
SCALING_PROBE_MIN_WORK_NS = 100_000_000
# The duplicated work has to stay a small share of the block that pays for it.
# A quarter of one execution, not an eighth: the probe is memoised for hundreds
# of executions afterwards, so the share that matters is amortised and tiny,
# while a guard tight enough to bite on the first execution simply refuses to
# measure. At an eighth this declined every time on the benchmark's own
# GIL-releasing workload and the promotion it exists to trigger never fired.
SCALING_PROBE_MAX_SHARE = 4
# Fanned-out samples to take, keeping the fastest. Each costs one slice divided
# across the pool, so five of them cost well under one extra serial pass.
SCALING_PROBE_SAMPLES = 5
# Re-reads allowed while the stored probe sits below the promotion floor,
# before that reading is accepted as the body's answer rather than the
# machine's. Each costs one probe; the best of them is what is kept.
SCALING_PROBE_RETRIES = 3
GIL_THREAD_MIN_FRACTION = 0.5
# A two-worker run of the same work cannot honestly come back much slower than
# running it on one: the slice is sized so the dispatch it pays for is a couple
# of percent of it. Below this the machine had other tenants, and the reading
# describes them rather than the body.
SCALING_MIN_CREDIBLE_SPEEDUP = 0.8


# Standing the pool up costs an interpreter start and a re-import of the program
# in every worker. Measured at ~470ms for 12 workers on a spawn platform with a
# light import graph, against a modelled dispatch overhead of ~43ms for the same
# block, so a first dispatch judged without this term is judged on a tenth of
# its real cost. The seed under-charges deliberately: the one dispatch that has
# to use it is the one that cannot have measured anything yet, and a seed set
# too high declines a block that would have won. It is replaced by the measured
# figure as soon as this process has stood a pool up once.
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
