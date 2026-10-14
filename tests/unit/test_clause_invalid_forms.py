from __future__ import annotations

import pytest

from lucen.analysis.scanner import parse_clause_text
from lucen.clauses.registry import validate_clause
from lucen.support.errors import ClauseValueError


@pytest.mark.parametrize(
    "text",
    [
        "calibrate=absent()",
        "calibrate=[1]",
        "depend=absent(order=key)",
        "depend=true",
        "on_error=3",
        "strict=absent(allow=[])",
        "strict=[true]",
        "strict=false(allow=[])",
        "on_fallback=3",
        "timeout=absent",
        "reduction_order=absent(combine=fn)",
        "reduction_order=true",
        "reduce=absent(fn=fn, identity=0)",
        "reduce=true",
        "grainsize=absent",
        "progress=absent(cb)",
        "progress=3",
        "affinity=absent(cores=[0])",
        "affinity=true",
        "backend=sequential(chunks=1)",
        "backend=3",
    ],
)
def test_invalid_start_clause_forms_report_the_key_and_accepted_forms(text):
    ((key, value),) = parse_clause_text(text).items()
    with pytest.raises(ClauseValueError) as caught:
        validate_clause("START", key, value)
    assert key in str(caught.value)
    assert "Accepted" in str(caught.value) or "accepted" in str(caught.value)


@pytest.mark.parametrize(
    "text", ["args=absent(only=[xs])", "args=true", "qualname=true", "qualname=3(module=foo)"]
)
def test_invalid_trust_clause_forms_are_rejected(text):
    ((key, value),) = parse_clause_text(text).items()
    with pytest.raises(ClauseValueError):
        validate_clause("TRUST", key, value)
