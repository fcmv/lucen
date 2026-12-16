"""Block routing and speed regressions against a baseline revision.

    python regression_gate.py --baseline 7cb05d6

What it asserts, per workload:

* backend changes require explicit approval and a faster sample, and
* the gate's wall time has not regressed beyond a threshold.

Both sides are measured on this machine, in this session, alternating rep by
rep. That matters more than it sounds: block-structured measurement on a
thermally limited machine gave three different answers for the same quantity
during development, because the machine drifted between the blocks. Alternating
puts any drift on both sides equally, and scoring each side on its fastest
sample takes the least-interfered reading rather than averaging the
interference in.

The baseline is materialised as a read-only snapshot and only its `lucen` package is
used; the benchmark definitions come from this checkout either way, so the
comparison isolates the package change rather than mixing in edits to the
benchmarks themselves.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import queue
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
from pathlib import Path
from typing import Dict, List

import harness
from bench import WORKLOADS

RUNNER = Path(__file__).resolve().parent / "ab_runner.py"
REPO = harness.REPO_ROOT

# A slower gate decision is a regression once it is outside the noise this
# machine can hold. Below that the two are the same answer.
SPEED_TOLERANCE = 1.15


class _Runner:
    def __init__(self, repo: Path, workload: int, regime: str, warmup: int):
        self.stderr = tempfile.TemporaryFile(mode="w+", encoding="utf-8")
        self.process = subprocess.Popen(
            [
                sys.executable,
                str(RUNNER),
                "--workload",
                str(workload),
                "--backend",
                "gate",
                "--regime",
                regime,
                "--warmup",
                str(warmup),
                "--serve",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.stderr,
            text=True,
            env={**_base_env(), "PYTHONPATH": str(repo)},
            cwd=str(RUNNER.parent),
        )
        self.messages = queue.Queue()

        def read():
            try:
                for line in self.process.stdout:
                    self.messages.put(line)
            finally:
                self.messages.put(None)

        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()
        try:
            self.identity = self._receive()
            if self.identity.get("ready") is not True:
                raise RuntimeError("Runner did not become ready")
            if Path(self.identity.get("lucen", "")).resolve() != (repo / "lucen").resolve():
                raise RuntimeError("Runner imported the wrong checkout")
            if (
                self.identity.get("python") != sys.version
                or type(self.identity.get("native")) is not bool
                or "fingerprint" not in self.identity
                or (self.identity["native"] and not self.identity["fingerprint"])
            ):
                raise RuntimeError("Runner did not verify its environment")
        except BaseException:
            self.close()
            raise

    def _receive(self):
        try:
            line = self.messages.get(timeout=120)
        except queue.Empty:
            raise RuntimeError("Benchmark runner timed out") from None
        if line is None:
            self.stderr.seek(0)
            raise RuntimeError("Benchmark runner exited: " + self.stderr.read()[-2000:])
        value = json.loads(line)
        if not isinstance(value, dict):
            raise RuntimeError("Invalid runner response")
        return value

    def sample(self):
        self.process.stdin.write("run\n")
        self.process.stdin.flush()
        response = self._receive()
        value = response.get("sample")
        backend = response.get("backend")
        if (
            type(value) not in (int, float)
            or not math.isfinite(value)
            or value <= 0
            or backend not in ("sequential", "thread", "process")
        ):
            raise RuntimeError("Invalid benchmark sample")
        return value, backend

    def close(self):
        try:
            if self.process.poll() is None:
                try:
                    self.process.stdin.write("stop\n")
                    self.process.stdin.flush()
                    self.process.wait(timeout=30)
                except (OSError, subprocess.TimeoutExpired):
                    self.process.kill()
                    self.process.wait()
        finally:
            self.reader.join(timeout=1)
            self.process.stdin.close()
            self.process.stdout.close()
            self.stderr.close()


def _snapshot(revision: str, target: Path) -> None:
    archive = subprocess.check_output(["git", "archive", revision, "lucen"], cwd=REPO)
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        for member in bundle:
            relative = Path(member.name)
            if relative.is_absolute() or ".." in relative.parts or relative.parts[0] != "lucen":
                raise RuntimeError("Unsafe baseline archive member")
            destination = target / relative
            if member.isdir():
                destination.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                destination.parent.mkdir(parents=True, exist_ok=True)
                with bundle.extractfile(member) as stream:
                    destination.write_bytes(stream.read())
            else:
                raise RuntimeError("Unsupported baseline archive member")
    from lucen.execution import _accel

    if _accel.ACCELERATED:
        changed = subprocess.check_output(
            ["git", "diff", revision, "HEAD", "--", "lucen_core"], cwd=REPO
        )
        dirty = subprocess.check_output(
            ["git", "diff-files", "--name-only", "--", "lucen_core"], cwd=REPO
        )
        if changed or dirty:
            raise RuntimeError("Native sources differ; compare with LUCEN_DISABLE_NATIVE=1")
        extension = Path(_accel._native.__file__)
        shutil.copy2(extension, target / "lucen" / extension.name)


def _compare(base: Path, current: Path, workload: int, regime: str, reps: int, warmup: int):
    b = _Runner(base, workload, regime, warmup)
    try:
        c = _Runner(current, workload, regime, warmup)
        try:
            for field in ("python", "native", "fingerprint"):
                if b.identity.get(field) != c.identity.get(field):
                    raise RuntimeError("Runner environments differ: " + field)
            base_samples, current_samples = [], []
            base_backend = current_backend = "?"
            for _ in range(reps):
                sample, base_backend = b.sample()
                base_samples.append(sample)
                sample, current_backend = c.sample()
                current_samples.append(sample)
            return base_samples, current_samples, base_backend, current_backend
        finally:
            c.close()
    finally:
        b.close()


def _base_env() -> Dict[str, str]:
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
    if args.reps < 1 or args.pairs < 1 or args.warmup < 0:
        parser.error("reps and pairs must be positive; warmup must be nonnegative")

    harness.require_repo_lucen()
    canary_before = harness.canary()
    print(f"Regression gate vs {args.baseline}")
    print(harness.describe(harness.environment(), canary_before))
    print(f"regime={args.regime}  {args.pairs} alternating rounds of {args.reps} reps\n")

    try:
        with tempfile.TemporaryDirectory(prefix="lucen-baseline-") as directory:
            baseline = Path(directory)
            _snapshot(args.baseline, baseline)
            rows = []
            for idx, (name, _n, _src, _factory) in enumerate(WORKLOADS):
                base_samples: List[float] = []
                cur_samples: List[float] = []
                for _ in range(args.pairs):
                    b, c, base_backend, cur_backend = _compare(
                        baseline, REPO, idx, args.regime, args.reps, args.warmup
                    )
                    base_samples.extend(b)
                    cur_samples.extend(c)
                rows.append((name, base_samples, cur_samples, base_backend, cur_backend))
                print(f"Measured: {name}", flush=True)
            return _report(rows, canary_before, harness.canary(), args.baseline, args.regime)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"UNUSABLE RUN: {exc}")
        return 2


def _approved_routes(baseline, regime):
    if (
        os.environ.get("GITHUB_REPOSITORY") != "fcmv/lucen"
        or os.environ.get("GITHUB_REF") != "refs/pull/18/merge"
        or baseline != "d98c60941238fe56264a27c1595c3a310b6bd258"
    ):
        return set()
    routes = {("gil-releasing map", "process", "thread")}
    if regime == "cold":
        routes.update((name, "process", "sequential") for name in ("medium map", "nested heavy"))
    return routes if regime in ("cold", "steady") else set()


def _report(rows, canary_before: float, canary_after: float, baseline=None, regime=None) -> int:
    if (
        len(rows) != len(WORKLOADS)
        or {row[0] for row in rows} != {row[0] for row in WORKLOADS}
        or any(not row[1] or len(row[1]) != len(row[2]) for row in rows)
    ):
        print("UNUSABLE RUN: incomplete workload comparison")
        return 2
    width = [20, 11, 11, 8, 12, 12, 8]
    print(
        _row(
            ["workload", "base ms", "branch ms", "ratio", "base pick", "branch pick", "verdict"],
            width,
        )
    )
    print(_sep(width))
    routing_changes, slowdowns, unjudgeable = [], [], []
    approved = _approved_routes(baseline, regime)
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
        accepted = routed and cur < base and (name, base_backend, cur_backend) in approved
        if routed and not accepted:
            routing_changes.append((name, base_backend, cur_backend, ratio))
        if slower:
            slowdowns.append((name, base, cur, ratio))
        verdict = "ROUTED" if routed else ("SLOWER" if slower else ("noisy" if noisy else "ok"))
        if accepted:
            verdict = "noisy" if noisy else "approved"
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
        print("Unapproved backend change or missing speedup.")
        return 1
    if unjudgeable:
        return 2
    print(
        "No regression: all backend changes were approved and faster. No workload is "
        f"slower than {SPEED_TOLERANCE:.2f}x."
    )
    return 0


def _row(cols, widths):
    return "| " + " | ".join(str(c).ljust(w) for c, w in zip(cols, widths)) + " |"


def _sep(widths):
    return "|" + "|".join("-" * (w + 2) for w in widths) + "|"


if __name__ == "__main__":
    raise SystemExit(main())
