"""Backend-selection validation: the gate must pick the fastest backend.

Run it against the working tree, on an idle machine:

    PYTHONPATH=<repo> python routing_check.py

The gate is adaptive, so the question has two answers and the script reports
both. In the `cold` regime every rep is the first execution in a fresh program,
which is what a script that runs its block once actually pays. In `steady` the
block has settled, which is what a block inside a long-running program pays.
A backend that wins one regime need not win the other, and the gate is held to
the fastest backend measured in the *same* regime.
"""

from __future__ import annotations

import argparse

import harness
from bench import WORKLOADS, build_spec, iterable_for

from lucen.execution.dispatch import execute
from lucen.support import config

BACKENDS = ("sequential", "thread", "process")
STEADY_WARMUP = 12


def _one_run(spec, analysis, factory, n, backend):
    """One execution. A forced backend bypasses the gate; `None` is the gate."""

    def run() -> str:
        env = factory(n)
        if backend is None:
            execute(spec, iterable_for(analysis, env), env)
        else:
            with harness.machinery_only():
                execute(spec, iterable_for(analysis, env), env, force_backend=backend)
        return harness.backend_used()

    return run


def _correctness(spec, analysis, src, factory, n):
    gold = harness.golden(src, factory, n)
    keys = harness.data_keys(factory(n))
    verdict = {}
    for label, backend in (("seq", "sequential"), ("thr", "thread"), ("proc", "process")):
        env = factory(n)
        with harness.machinery_only():
            execute(spec, iterable_for(analysis, env), env, force_backend=backend)
        verdict[label] = harness.bit_identical(env, gold, keys)
    env = factory(n)
    execute(spec, iterable_for(analysis, env), env)
    verdict["gate"] = harness.bit_identical(env, gold, keys)
    return verdict


def _routing_row(spec, analysis, factory, n, regime, reps):
    """Forced backends measure the machinery; the gate measures the decision.

    All four are interleaved in one measurement so the machine treats them
    alike, and compared on their fastest sample rather than their median.
    """
    runs = {b: _one_run(spec, analysis, factory, n, b) for b in BACKENDS}
    runs["gate"] = _one_run(spec, analysis, factory, n, None)
    samples = harness.measure_interleaved(
        runs, regime=regime, reps=reps, warmup=STEADY_WARMUP if regime == harness.STEADY else 0
    )

    flags = set()
    by_actual = {}
    for backend in BACKENDS:
        sample = samples[backend]
        actual = sample.settled_backend
        if actual not in by_actual or sample.fastest < by_actual[actual].fastest:
            by_actual[actual] = sample
        if sample.noisy:
            flags.add(f"{backend} spread {sample.spread:.1f}x")
        if not sample.stable:
            flags.add(f"{backend} changed backend mid-measurement")

    gate = samples["gate"]
    if gate.noisy:
        flags.add(f"gate spread {gate.spread:.1f}x")
    if not gate.stable:
        flags.add("gate changed backend mid-measurement")

    fastest = min(by_actual, key=lambda b: by_actual[b].fastest)
    return by_actual, fastest, gate, sorted(flags)


def _gap(by_actual, fastest, gate) -> float:
    """How much slower the gate's choice is than the fastest backend."""
    picked = by_actual.get(gate.settled_backend)
    picked_ms = picked.fastest if picked else gate.fastest
    return picked_ms / by_actual[fastest].fastest


def _matched(by_actual, fastest, gate) -> bool:
    return gate.settled_backend == fastest or _gap(by_actual, fastest, gate) <= harness.MATCH_MARGIN


def _print_correctness(rows) -> None:
    w = [20, 6, 6, 8, 6, 10]
    print("## Correctness (bit-identical to plain Python)\n")
    print(_row(["workload", "seq", "thread", "process", "gate", "all match?"], w))
    print(_sep(w))
    for name, v in rows:
        mark = {True: "ok", False: "DIFF"}
        print(
            _row(
                [
                    name,
                    mark[v["seq"]],
                    mark[v["thr"]],
                    mark[v["proc"]],
                    mark[v["gate"]],
                    "yes" if all(v.values()) else "NO",
                ],
                w,
            )
        )
    print()


def _print_routing(regime, rows) -> None:
    w = [20, 9, 9, 9, 11, 11, 6, 7]
    note = {
        harness.COLD: "every rep is a first execution in a fresh program",
        harness.STEADY: "the block has settled; once-per-process costs are in the warm-up",
    }[regime]
    print(f"## Routing, {regime} regime -- {note}\n")
    print(
        _row(["workload", "seq", "thread", "process", "fastest", "gate pick", "gap", "match?"], w)
    )
    print(_sep(w))
    for name, by_actual, fastest, gate, _ in rows:

        def cell(backend, measured=by_actual):
            return f"{measured[backend].fastest * 1000:.1f}" if backend in measured else "  -"

        print(
            _row(
                [
                    name,
                    cell("sequential"),
                    cell("thread"),
                    cell("process"),
                    fastest,
                    gate.settled_backend,
                    f"{_gap(by_actual, fastest, gate):.2f}x",
                    "yes" if _matched(by_actual, fastest, gate) else "NO",
                ],
                w,
            )
        )
    print()


def _print_verdict(regime, rows) -> int:
    mismatches = [r for r in rows if not _matched(r[1], r[2], r[3])]
    ties = [r for r in rows if r[3].settled_backend != r[2] and _matched(r[1], r[2], r[3])]
    flagged = [(r[0], r[4]) for r in rows if r[4]]
    if mismatches:
        print(f"### Mismatches in the {regime} regime\n")
        for name, by_actual, fastest, gate, _ in mismatches:
            picked = by_actual.get(gate.settled_backend)
            picked_ms = (picked.fastest if picked else gate.fastest) * 1000
            fastest_ms = by_actual[fastest].fastest * 1000
            print(
                f"  {name}: gate picked {gate.settled_backend} ({picked_ms:.1f} ms), "
                f"fastest is {fastest} ({fastest_ms:.1f} ms), "
                f"gap {picked_ms / fastest_ms:.2f}x"
            )
        print()
    if ties:
        print(f"### Within the {harness.MATCH_MARGIN:.0%} margin, {regime} regime\n")
        for name, by_actual, fastest, gate, _ in ties:
            print(
                f"  {name}: gate picked {gate.settled_backend}, {fastest} measured "
                f"{_gap(by_actual, fastest, gate):.2f}x faster - too close to call on "
                f"this machine"
            )
        print()
    if flagged:
        print(f"### Measurement quality warnings, {regime} regime\n")
        for name, notes in flagged:
            print(f"  {name}: {', '.join(notes)}")
        print()
    return 2 if flagged else (1 if mismatches else 0)


def _row(cols, widths):
    return "| " + " | ".join(str(c).ljust(w) for c, w in zip(cols, widths)) + " |"


def _sep(widths):
    return "|" + "|".join("-" * (w + 2) for w in widths) + "|"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--regime", choices=[harness.COLD, harness.STEADY, "both"], default="both")
    parser.add_argument("--reps", type=int, default=11)
    args = parser.parse_args()
    if args.reps < 1:
        parser.error("reps must be positive")

    harness.require_repo_lucen()
    config.set_active(config.Config())
    env_info = harness.environment()
    canary_before = harness.canary()
    print(f"Backend-selection validation\n{harness.describe(env_info, canary_before)}\n")

    specs = []
    correctness_rows = []
    for name, n, src, factory in WORKLOADS:
        analysis, _, spec = build_spec(src)
        if spec is None:
            print(f"Missing benchmark artifact: {name}")
            correctness_rows.append((name, dict.fromkeys(("seq", "thr", "proc", "gate"), False)))
            continue
        specs.append((name, n, factory, analysis, spec))
        correctness_rows.append((name, _correctness(spec, analysis, src, factory, n)))
    _print_correctness(correctness_rows)

    regimes = [harness.COLD, harness.STEADY] if args.regime == "both" else [args.regime]
    verdicts = []
    for regime in regimes:
        rows = []
        for name, n, factory, analysis, spec in specs:
            by_actual, fastest, gate, flags = _routing_row(
                spec, analysis, factory, n, regime, args.reps
            )
            rows.append((name, by_actual, fastest, gate, flags))
        _print_routing(regime, rows)
        verdicts.append(_print_verdict(regime, rows))

    canary_after = harness.canary()
    harness.shutdown()

    complaint = harness.drift_verdict(canary_before, canary_after)
    if complaint:
        print(f"UNUSABLE RUN: {complaint}")
        return 2
    correct = all(all(v.values()) for _, v in correctness_rows)
    if not correct:
        return 1
    if 2 in verdicts:
        print("INCONCLUSIVE: noisy or unsettled routing samples cannot establish a pass.")
        return 2
    if all(verdict == 0 for verdict in verdicts):
        print(
            "All workloads: the gate picked the fastest backend in every regime "
            "measured, and every backend is bit-identical to plain Python."
        )
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
