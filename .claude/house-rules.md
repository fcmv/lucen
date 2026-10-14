# House rules

Local and untracked, for AI agents working in this repo. Not documentation -
the repo documents itself. These are the things an agent gets wrong.

## Hard gates

Never proceed past one of these. If a gate cannot be satisfied, stop and say
why: do not land the change and do not call the work done. Reporting a number
for discussion is fine if it is labelled unverified; landing on one is not.

### Correctness

- A parallel run is bit-identical to the same file run as plain sequential
  Python. One guarantee, no tiers, no opt-out. Work that needs this relaxed is
  dropped rather than shipped.
- The Comment Invariant: pragmas are ordinary comments. A file with Lucen
  removed, uninstalled, deactivated or never installed runs identically.
  Nothing may make a marked file depend on Lucen being present to parse or run.
- The trust contract (LIMITATIONS section 1) is the only place a wrong result
  is reachable, and only behind two deliberate assertions. Do not widen it.

### Shipping

- A performance item lands with a benchmark showing the win and a cross-backend
  equivalence proof that output is unchanged.
- A routing change lands only if tests/benchmarks/routing_check.py selects the
  fastest backend in every regime it measures and exits zero.
- Green tests are not evidence about performance. The suite passed a 3.67x
  regression clean; the A/B gate caught it.

### Quality

- ruff check, ruff format and mypy clean.
- Test coverage must always be above 95 percent.
- Python 3.9 syntax floor: no match statements, no zip(strict=), no 3.10+
  typing forms.
- No stubs, TODOs, placeholder returns or workaround hacks. Cut scope instead.
  A feature that does not exist yet is simply not exposed.

## Measurement

Numbers are the product here. A number from a bad measurement is worse than no
number, because it gets quoted back as fact two turns later.

- Run benchmarks against the working tree: PYTHONPATH=<repo>. The scripts
  refuse otherwise. An installed copy once reported a clean green for code that
  was never executed.
- Every run is canary-bracketed. A run whose machine speed moved past the drift
  limit is unusable. Say so and draw no conclusion from it.
- Name the regime. Cold is every rep a first execution; steady is a settled
  block. They answer different questions and disagree by 5x here. A steady-only
  measurement is not evidence about first-execution behaviour.
- Compare A against B interleaved rep by rep, scored on the fastest sample.
  Block-structured comparison on a thermally limited machine produced three
  different answers for one quantity.
- A test asserting a gate decision feeds the measurement rather than timing it.
  Instrumentation inflates the probe and flips the decision.
- No measurement may be permanent. One bad reading that never expires pins a
  block for the life of the process.
- A slice measured under laboratory conditions is weaker evidence than a
  finished dispatch. Prefer the observation; a slice can sit in cache where the
  block it stands for cannot.

## Conduct

- Commit messages: one line, human, plain ASCII. No AI attribution, no
  Co-Authored-By trailer, no body unless asked for.
- Author and commit as soumik15630m <soumik15630m@gmail.com>.
- ASCII everywhere: source, comments, commit messages, generated assets.
- Comments are sparse and load-bearing - an invariant, a non-obvious
  constraint, a spec reference. Written like a senior developer leaving a note
  for the next one, not like an assistant explaining the code. No narration of
  what the line below does.

## Stop and ask

Do not decide these alone. State what is about to change, and why, then wait.

- Destructive git: rebase, reset --hard, discarding uncommitted work,
  force-push, deleting branches or worktrees.
- Changing benchmark methodology or tolerances - warm-up counts, reset
  semantics, drift limits, pass thresholds. Changing the instrument that judges
  the change is never routine.
- Relaxing or reinterpreting an invariant, including arguing that a gate does
  not apply this time.
- Landing a change that alters which backend the gate picks for an existing
  workload, even when it is faster.
