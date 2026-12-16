from __future__ import annotations

from types import SimpleNamespace

import pytest

from lucen.analysis.scanner import parse_clause_text
from lucen.execution import preflight
from lucen.support import config


@pytest.fixture(autouse=True)
def clean_config():
    previous = config.active()
    config.set_active(config.Config())
    yield
    config.set_active(previous)


def spec(clauses, paths=(), trusted=()):
    return SimpleNamespace(
        clauses=parse_clause_text(clauses),
        filename="job.py",
        line=1,
        called_paths=paths,
        trusted_names=frozenset(trusted),
    )


@pytest.mark.parametrize(
    "clauses, message",
    [
        ("reduce=custom(fn=missing, identity=0)", "not resolvable"),
        ("on_error=custom(handler=missing)", "accepting"),
        ("progress=callback(missing)", "not resolvable"),
        ("progress=callback(cb, include_result=true)", "not supported"),
        ("on_fallback=custom(handler=missing)", "not resolvable"),
        ("timeout=1(on_timeout=missing)", "not resolvable"),
    ],
)
def test_unresolvable_callbacks_fail_before_execution(clauses, message):
    result = preflight.check(spec(clauses), {}, None)
    assert not result.ok
    assert message in result.refusal.message
    assert result.refusal.file == "job.py"


def test_reducer_smoke_test_reports_the_original_failure():
    def combine(left, right):
        raise ValueError("invalid identity")

    result = preflight.check(
        spec("reduce=custom(fn=combine, identity=0)"), {"combine": combine}, None
    )
    assert not result.ok
    assert "ValueError: invalid identity" in result.refusal.message


def test_custom_reducer_preserves_identity_and_tree_choice():
    combine = lambda left, right: left + right
    result = preflight.check(
        spec("reduce=custom(fn=combine, identity=3, tree=false)"), {"combine": combine}, None
    )
    assert result.ok
    assert result.reduce_fn is combine
    assert result.reduce_identity == 3
    assert result.reduce_tree is False


@pytest.mark.parametrize("handler", [lambda value: value, lambda index, error: None])
def test_error_handler_arity_is_checked(handler):
    result = preflight.check(spec("on_error=custom(handler=handler)"), {"handler": handler}, None)
    assert result.ok is preflight._accepts_two(handler)
    assert result.on_error_handler is (handler if result.ok else None)


def test_timeout_and_fallback_handlers_are_resolved():
    handler = lambda error: None
    result = preflight.check(
        spec("timeout=1(on_timeout=handler), on_fallback=custom(handler=handler)"),
        {"handler": handler},
        None,
    )
    assert result.ok
    assert result.on_timeout_handler is result.on_fallback_handler is handler


def test_declared_trusted_helpers_bypass_purity_checks():
    def stateful():
        return print("effect")

    result = preflight.check(
        spec("", paths=("helper",), trusted=("helper",)), {"helper": stateful}, None
    )
    assert result.ok


def test_missing_helpers_are_left_for_normal_python_name_resolution():
    assert preflight.check(spec("", paths=("missing",)), {}, None).ok


def test_dotted_resolution_handles_missing_attributes_and_imports():
    assert preflight._resolve("box.missing", {"box": SimpleNamespace()}, None) is None
    assert preflight._resolve("xml.etree.ElementTree.Element", {}, None).__name__ == "Element"
    assert preflight._resolve("xml.etree.ElementTree.missing", {}, None) is None
    assert preflight._resolve("absent_callback_package.handler", {}, None) is None


def test_unpicklable_arguments_report_a_preflight_error():
    problem = preflight.first_chunk_picklable((lambda: None,))
    assert problem and "<lambda>" in problem


def test_picklable_arguments_clear_the_serialization_preflight():
    assert preflight.first_chunk_picklable(([1, 2], {"value": b"data"})) is None
