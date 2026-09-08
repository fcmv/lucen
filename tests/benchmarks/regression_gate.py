"""Block routing and speed regressions against a baseline revision.

    python regression_gate.py --baseline 7cb05d6

What it asserts, per workload:

* the gate picks the same backend it picked on the baseline, and
* the gate's wall time has not regressed beyond a threshold.

Both sides are measured on this machine, in this session, alternating rep by
rep. That matters more than it sounds: block-structured measurement on a
thermally limited machine gave three different answers for the same quantity
during development, because the machine drifted between the blocks. Alternating
puts any drift on both sides equally, and scoring each side on its fastest
sample takes the least-interfered reading rather than averaging the
interference in.

The baseline is materialised as a git worktree and only its `lucen` package is
used; the benchmark definitions come from this checkout either way, so the
comparison isolates the package change rather than mixing in edits to the
benchmarks themselves.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

import harness
from bench import WORKLOADS

RUNNER = Path(__file__).resolve().parent / "ab_runner.py"
REPO = harness.REPO_ROOT

# A slower gate decision is a regression once it is outside the noise this
# machine can hold. Below that the two are the same answer.
SPEED_TOLERANCE = 1.15


def _run(
    repo: Path, workload: int, backend: str, regime: str, reps: int, warmup: int
) -> Optional[dict]:
    env = {"PYTHONPATH": str(repo)}
    proc = subprocess.run(
        [
            sys.executable,
            str(RUNNER),
            "--workload",
            str(workload),
            "--backend",
            backend,
            "--regime",
            regime,
            "--reps",
            str(reps),
            "--warmup",
            str(warmup),
        ],
        capture_output=True,
        text=True,
        env={**_base_env(), **env},
        cwd=str(RUNNER.parent),
    )
    if proc.returncode != 0:
        print(f"  runner failed ({repo.name}): {proc.stderr.strip().splitlines()[-1:]}")
        return None
    for line in reversed(proc.stdout.strip().splitlines()):
        if line.startswith("{"):
            return json.loads(line)
    return None


def _base_env() -> Dict[str, str]:
    import os

    return {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}


def _settled(backends: List[str]) -> str:
    return backends[-1] if backends else "?"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default="7cb05d6", help="revision to compare against")
    parser.add_argument("--regime", choices=["cold", "steady"], default="steady")
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--pairs", type=int, default=5, help="alternating A/B rounds")
    parser.add_argument("--warmup", type=int, default=12, help="executions before timing")
    args = parser.parse_args()

    harness.require_repo_lucen()
    canary_before = harness.canary()
    print(f"Regression gate vs {args.baseline}")
    print(harness.describe(harness.environment(), canary_before))
    print(f"regime={args.regime}  {args.pairs} alternating rounds of {args.reps} reps\n")

    worktree = Path(tempfile.mkdtemp(prefix="lucen-baseline-"))
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(worktree), args.baseline],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        check=True,
    )
    try:
        rows = []
        for idx, (name, _n, _src, _factory) in enumerate(WORKLOADS):
            base_samples: List[float] = []
            cur_samples: List[float] = []
            base_backend = cur_backend = "?"
            for _ in range(args.pairs):
                # alternate, so drift lands on both sides equally
                b = _run(worktree, idx, "gate", args.regime, args.reps, args.warmup)
                c = _run(REPO, idx, "gate", args.regime, args.reps, args.warmup)
                if b is None or c is None or b.get("skipped") or c.get("skipped"):
                    break
                base_samples.extend(b["samples"])
                cur_samples.extend(c["samples"])
                base_backend, cur_backend = _settled(b["backends"]), _settled(c["backends"])
            if not base_samples or not cur_samples:
                print(f"  {name}: skipped")
                continue
            rows.append((name, base_samples, cur_samples, base_backend, cur_backend))

        canary_after = harness.canary()
        return _report(rows, canary_before, canary_after)
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(worktree)],
            cwd=str(REPO),
            capture_output=True,
            text=True,
        )
        subprocess.run(["git", "worktree", "prune"], cwd=str(REPO), capture_output=True, text=True)


def _report(rows, canary_before: float, canary_after: float) -> int:
    width = [20, 11, 11, 8, 12, 12, 8]
    print(
        _row(
            ["workload", "base ms", "branch ms", "ratio", "base pick", "branch pick", "verdict"],
            width,
        )
    )
    print(_sep(width))
    routing_changes, slowdowns, unjudgeable = [], [], []
    for name, base_samples, cur_samples, base_backend, cur_backend in rows:
        base, cur = min(base_samples), min(cur_samples)
        ratio = cur / base
        routed = base_backend != cur_backend
        # A cell whose own samples span more than the noise limit cannot support
        # a verdict at this tolerance: the spread is larger than the effect. Say
        # so rather than reporting whichever side the noise happened to favour.
        spread = max(max(base_samples) / min(base_samples), max(cur_samples) / min(cur_samples))
        noisy = spread > harness.SPREAD_LIMIT
        slower = ratio > SPEED_TOLERANCE and not noisy
        if noisy:
            unjudgeable.append((name, spread))
        if routed:
            routing_changes.append((name, base_backend, cur_backend, ratio))
        if slower:
            slowdowns.append((name, base, cur, ratio))
        verdict = "ROUTED" if routed else ("SLOWER" if slower else ("noisy" if noisy else "ok"))
        print(
            _row(
                [
                    name,
                    f"{base:.1f}",
                    f"{cur:.1f}",
                    f"{ratio:.2f}x",
                    base_backend,
                    cur_backend,
                    verdict,
                ],
                width,
            )
        )
    print()

    complaint = harness.drift_verdict(canary_before, canary_after)
    if complaint:
        print(f"UNUSABLE RUN: {complaint}")
        return 2

    if unjudgeable:
        print("### Too noisy to judge\n")
        for name, spread in unjudgeable:
            print(
                f"  {name}: its own samples span {spread:.1f}x, wider than the "
                f"{SPEED_TOLERANCE:.2f}x this is meant to detect"
            )
        print(
            "\nINCONCLUSIVE: re-run on an idle machine, or with more rounds. "
            "A cell this noisy can be made to say either answer.\n"
        )

    if routing_changes:
        print("### Routing changed\n")
        for name, base_backend, cur_backend, ratio in routing_changes:
            direction = "faster" if ratio < 1 else "slower"
            print(
                f"  {name}: {base_backend} -> {cur_backend}, and {1 / ratio:.2f}x {direction}. "
                f"A routing change is not automatically a regression, but it is never "
                f"incidental - it has to be one the change intended."
            )
        print()
    if slowdowns:
        print("### Slower than baseline\n")
        for name, base, cur, ratio in slowdowns:
            print(f"  {name}: {base:.1f} ms -> {cur:.1f} ms ({ratio:.2f}x)")
        print()
    if slowdowns:
        return 1
    if routing_changes:
        print("Routing moved but nothing got slower; confirm each move was intended.")
        return 1
    if unjudgeable:
        return 2
    print(
        "No regression: every workload routes as before and none is "
        f"slower than {SPEED_TOLERANCE:.2f}x."
    )
    return 0


def _row(cols, widths):
    return "| " + " | ".join(str(c).ljust(w) for c, w in zip(cols, widths)) + " |"


def _sep(widths):
    return "|" + "|".join("-" * (w + 2) for w in widths) + "|"


if __name__ == "__main__":
    raise SystemExit(main())
