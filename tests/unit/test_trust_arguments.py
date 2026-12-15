from __future__ import annotations

import ast
from types import SimpleNamespace

import pytest

from lucen.analysis import trust
from lucen.analysis.rewriter import Classification, LoopDomain, TargetInfo, analyze_source
from lucen.analysis.scanner import parse_clause_text, scan_source
from lucen.support.errors import (
    ErrorsMode,
    clear_fallback_report,
    get_fallback_report,
    set_errors_mode,
)


@pytest.fixture(autouse=True)
def clean_reports():
    set_errors_mode(ErrorsMode.REPORT)
    clear_fallback_report()
    yield
    clear_fallback_report()


@pytest.mark.parametrize(
    "args, violation",
    [
        ("checked", "out"),
        ("unchecked", None),
        ("unchecked(only=[out])", None),
        ("unchecked(only=[xs])", "out"),
        ("unchecked(skip_runtime_check=true)", None),
    ],
)
def test_trusted_calls_require_an_explicit_waiver_for_shared_outputs(args, violation):
    call = ast.parse("helper(xs[i], destination=out)", mode="eval").body
    analysis = SimpleNamespace(
        domain=LoopDomain(frozenset({"i"}), frozenset()),
        targets={
            "xs": TargetInfo(Classification.OUTER_READONLY),
            "out": TargetInfo(Classification.SHARED_INDEXED_SAFE),
        },
    )
    pragma = SimpleNamespace(clauses=parse_clause_text("args=" + args))
    assert trust._argument_violation(call, analysis, pragma) == violation


def test_trusted_shared_argument_drops_only_the_affected_block():
    source = (
        "# LUCEN TRUST\ndef helper(out, index):\n    return out[index] + 7\n"
        "# LUCEN START\nfor i in range(len(out)):\n    out[i] = helper(out, i)\n# LUCEN END\n"
    )
    scan = scan_source(source, "job.py")
    analyses = analyze_source(source, scan, "job.py")
    dropped = trust.blocks_to_drop(scan, analyses, ast.parse(source), "job.py")
    assert dropped == {scan.blocks[0].start.lineno}
    assert get_fallback_report()[-1].error == "TrustedArgumentError"


@pytest.mark.parametrize("qualified", [False, True])
def test_ambiguous_trusted_names_require_qualified_pragmas(qualified):
    qualifier = " qualname=A.helper" if qualified else ""
    second = " qualname=B.helper" if qualified else ""
    source = (
        "class A:\n    # LUCEN TRUST" + qualifier + "\n    def helper(self):\n        return 1\n"
        "class B:\n    # LUCEN TRUST" + second + "\n    def helper(self):\n        return 2\n"
        "# LUCEN START\nfor i in range(len(out)):\n    out[i] = helper()\n# LUCEN END\n"
    )
    scan = scan_source(source, "job.py")
    analyses = analyze_source(source, scan, "job.py")
    dropped = trust.blocks_to_drop(scan, analyses, ast.parse(source), "job.py")
    assert bool(dropped) is not qualified
    if not qualified:
        assert get_fallback_report()[-1].error == "AmbiguousTrustedNameError"


def test_invalid_analyses_and_trailing_trust_pragmas_do_not_create_rewrites():
    source = "# LUCEN START\nresult = (x for x in rows)\n# LUCEN END\n# LUCEN TRUST\n"
    scan = scan_source(source, "job.py")
    analyses = analyze_source(source, scan, "job.py")
    assert trust.blocks_to_drop(scan, analyses, ast.parse(source), "job.py") == set()
