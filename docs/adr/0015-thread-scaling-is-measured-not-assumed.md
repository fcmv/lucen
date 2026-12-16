# 0015. Thread scaling is measured, not assumed

## Context

The profitability gate projected a block's parallel gain as
`per_iteration_cost x iterations x (1 - 1/workers)`, the same expression for
both backends. That expression assumes every worker removes its share of the
serial time, which is true of a process worker and true of a thread only for
the part of the body that runs outside the GIL. Nothing in the source says how
large that part is: the same statement is a pure-Python multiply in one program
and a `hashlib` call over a megabyte in the next.

Two failures followed from the assumption, in opposite directions.

A block the shape rules pin to the thread backend ([0013](0013-interpreter-independent-routing.md)) --
an in-place mutation, a side effect through a reference -- was projected to
scale with the worker count even when its body never yielded the GIL. The gate
called it profitable, the dispatch bought nothing, and the block paid the
overhead for a speedup of one.

A dense map whose body spends its time in a C call that releases the GIL was
routed to the process backend on shape, because it writes a slab. Threads would
have run it with no marshalling at all. The break-even body cost differs by
roughly twenty times between the two overhead models, so a map in that band
was declined as unprofitable on the process model and ran sequentially, while
the thread path would have cleared the bar comfortably.

Both are the same missing quantity, and it is not derivable from the source.

## Decision

Measure the share of the body that runs outside the GIL, and let the gain term
carry an Amdahl factor at the measured fraction rather than a free-scaling
assumption. An unmeasured body keeps the old expression, so absent a
measurement nothing changes.

The fraction comes from whichever of two sources is available.

A **slice probe** times a slice of the body on one worker and again split
across the pool, and derives the fraction from the observed speedup. It fans
out to the worker count the dispatch will actually use rather than to two and
extrapolating, because Amdahl's law will carry a two-worker reading up to
twelve and the machine will not: the other eleven include SMT siblings worth a
fraction of a core and E-cores worth less. The slice is sized per worker for
the same reason - sized in total and then split, each worker gets a sliver and
the reading describes the cost of handing work over rather than the body. It
re-runs the body, so it is confined to the case where re-running is provably
unobservable: a dense map, no reduction to double-count, no in-place mutation
to repeat, no error collection, and a purity proof that was never waived by a
trust clause. Both runs write into records that are discarded. The slice is
sized to take a few milliseconds so it dwarfs the two dispatches it is timed
against, and the block must be large enough that the duplicated work is a small
share of it.

The serial and fanned-out timings are interleaved across the same number of
samples, and each side uses its fastest sample. A slow serial sample must not
inflate the inferred thread gain. The budget counts every duplicated iteration
on both sides without assuming the parallel speedup it is about to measure.

An **observation** of a finished thread dispatch -- the projected serial time
over the wall time it actually took -- costs nothing and is available for every
shape, including the ones the slice probe may not re-run. It arrives one
execution later than the probe, and it carries the dispatch overhead inside it,
so it is the more conservative of the two. A measurement outranks an
observation, and an observation expires after a bounded number of uses, so a
block judged unscalable on a noisy sample is retried rather than pinned.

A measured fraction also promotes a process-routed block to threads on a GIL
build, mirroring the free-threaded promotion 0013 already defines. Only a
measurement promotes; an explicit or forced `backend=` never does.

The store is keyed by block *and backend*. The two scale for unrelated reasons
-- a thread on how much of the body leaves the GIL, a process on how many of
the workers are cores that can run one at full speed -- so neither measurement
is allowed to answer for the other, and the slice probe, which splits the body
across two threads, only ever writes a thread fraction. A process dispatch has
no probe: its fraction comes solely from what finished dispatches achieved.

That matters because `W` is a worker count, not a count of cores that can each
run one at full speed. On the development machine `os.cpu_count()` reports 12
against 8 physical cores, and a measured process dispatch reached 5.78x where
`1 - 1/12` implies 10.46x. Nothing inside the process predicts that number, so
it has to be observed.

## Consequences

- The routing invariant holds in both regimes the routing check measures, with
  every backend bit-identical to plain Python on every workload.
- A GIL-releasing dense map is promoted rather than declined. The matrix carries
  one now (zlib over 64 KiB blocks) rather than leaving the case to a script
  beside it. Cold, the gate moved from process at 771 ms to thread at 133 ms,
  against 640 ms sequential; settled, from process at 135 ms to thread at 78 ms.
  The routing check confirms thread is the fastest available backend in both.
- The regime decides how much of this shows. Cold - every execution a first
  execution, which is what a script, a CLI invocation or a CI job runs - three
  of nine workloads change backend and two of those predate this work: medium
  map 2.3x faster and nested heavy 4.8x faster, both leaving the process path
  they could not pay for. Settled, only the promotion remains and the other
  eight workloads sit within noise of the baseline. A steady-only measurement
  is not evidence about either.
- A GIL-bound by-reference block stops parallelising once it has been observed
  not to scale, returning the dispatch overhead it was spending for nothing:
  109 ms to 80 ms on the validation workload.
- Routing can now differ between the first execution of a block and the second,
  because the observation only exists after a dispatch has finished. Output does
  not: every backend is bit-identical, which is what makes an adaptive gate
  admissible in the first place.
- A block that qualifies for the slice probe pays for duplicated work once. The
  floors are set so that cost is a small share of a block big enough to be worth
  measuring, and the result is memoised for the life of the process.
- The prescreen in the selector still costs every block on the process model,
  including blocks the shape rules pin to threads. That is a separate deviation
  from 0013 and is not addressed here.

Spec: technical specification sections 5.17, 16.3.
