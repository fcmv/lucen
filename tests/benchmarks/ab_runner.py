"""Measure one workload against one backend, for whichever `lucen` is imported.

The A/B gate runs this as a subprocess, alternating between two checkouts of
the package, so the two versions never share an interpreter and cannot warm
each other's caches, pools or memos. Timings go to stdout as JSON; everything
else goes to stderr so the caller can parse the result even when the run is
noisy with fallback reports.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

BENCHMARKS = Path(__file__).resolve().parent
if str(BENCHMARKS) not in sys.path:
    sys.path.insert(0, str(BENCHMARKS))

import harness  # noqa: E402
from bench import WORKLOADS, build_spec, iterable_for  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workload", type=int, required=True)
    parser.add_argument("--backend", default="gate")
    parser.add_argument("--reps", type=int, default=1)
    parser.add_argument("--regime", choices=["cold", "steady"], default="steady")
    # Settling can take more than a handful of executions: the pool warm-up
    # charge is amortised over the runs a block has had, so a block whose gain
    # only just clears the charge crosses over after several, not after one.
    parser.add_argument("--warmup", type=int, default=4)
    parser.add_argument("--serve", action="store_true")
    args = parser.parse_args()

    from lucen.execution import _accel, dispatch, process_backend
    from lucen.support import config

    config.set_active(config.Config())
    imported = Path(sys.modules["lucen"].__file__).resolve().parent
    expected = Path(os.environ["PYTHONPATH"]).resolve() / "lucen"
    if imported != expected:
        raise RuntimeError(f"Expected {expected}, imported {imported}")
    name, n, src, factory = WORKLOADS[args.workload]
    analysis, _, spec = build_spec(src)
    if spec is None:
        raise RuntimeError(f"Workload {name} could not be compiled")

    backend = None if args.backend == "gate" else args.backend

    def once() -> float:
        env = factory(n)
        t0 = time.perf_counter()
        dispatch.execute(spec, iterable_for(analysis, env), env, force_backend=backend)
        return (time.perf_counter() - t0) * 1000

    # steady: let the probe, any scaling measurement and the pool build land in
    # the warm-up so the timed reps measure the settled state
    if args.regime == "steady":
        for _ in range(args.warmup):
            once()

    if args.serve:
        native = _accel._native
        fingerprint = (
            hashlib.sha256(Path(native.__file__).read_bytes()).hexdigest() if native else None
        )
        print(
            json.dumps(
                {
                    "ready": True,
                    "lucen": str(imported),
                    "python": sys.version,
                    "native": _accel.ACCELERATED,
                    "fingerprint": fingerprint,
                }
            ),
            flush=True,
        )
        try:
            for line in sys.stdin:
                if line.strip() == "stop":
                    break
                if line.strip() != "run":
                    raise ValueError("Expected run or stop")
                if args.regime == "cold":
                    harness._reset(cold=True)
                elapsed = once()
                stats = list(dispatch.get_block_stats().values())
                print(
                    json.dumps(
                        {
                            "sample": elapsed,
                            "backend": stats[-1]["backend"] if stats else "?",
                        }
                    ),
                    flush=True,
                )
        finally:
            dispatch.shutdown()
            process_backend.shutdown()
        return 0

    samples, backends = [], []
    for _ in range(args.reps):
        if args.regime == "cold":
            harness._reset(cold=True)
        samples.append(once())
        stats = list(dispatch.get_block_stats().values())
        backends.append(stats[-1]["backend"] if stats else "?")

    dispatch.shutdown()
    process_backend.shutdown()
    print(
        json.dumps(
            {
                "name": name,
                "n": n,
                "requested": args.backend,
                "regime": args.regime,
                "samples": samples,
                "backends": backends,
                "lucen": str(Path(sys.modules["lucen"].__file__).resolve().parent),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
