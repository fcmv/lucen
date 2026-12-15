from __future__ import annotations

import sys

import pytest

from lucen import import_hook
from lucen.support import config


@pytest.fixture(autouse=True)
def clean_config():
    previous = config.active()
    config.set_active(config.Config())
    yield
    config.set_active(previous)


@pytest.mark.parametrize(
    "expression",
    [
        "[x * 2 for x in rows]",
        "[None if x == 2 else x for x in rows if x % 2 == 0]",
        "{x % 3 for x in rows}",
        "{x % 3 for x in rows if x > 1}",
        "{x % 3: x for x in rows}",
        "{x % 3: x for x in rows if x > 1}",
        "sum(x * 0.1 for x in rows)",
        "sum(x * 0.1 for x in rows if x > 1)",
        "sum((x * 0.1 for x in rows), 10)",
        "[v + x for x in rows for v in range(3)]",
        "[v + x for x in rows if x > 1 for v in range(3) if v != 1]",
        "{v + x for x in rows for v in range(3)}",
        "{v: x for x in rows for v in range(3)}",
    ],
)
@pytest.mark.parametrize("one_shot", [False, True])
def test_rewritten_comprehensions_match_python_without_leaking_targets(
    tmp_path, expression, one_shot
):
    source = (
        "# LUCEN START calibrate=false, backend=thread\nresult = " + expression + "\n# LUCEN END\n"
    )
    path = tmp_path / "comprehension.py"
    gold = {"rows": iter(range(8)) if one_shot else list(range(8))}
    exec(source, gold)
    rows_source = "iter(range(8))" if one_shot else "list(range(8))"
    path.write_text("rows = " + rows_source + "\n" + source, encoding="utf-8")
    entry = import_hook.rewrite_module(path.read_text(), str(path))
    assert entry.rewritten is not None
    assert entry.specs
    actual = import_hook.run_path(str(path), run_name="comprehension_case")
    assert actual["result"] == gold["result"]
    assert "x" not in actual and "v" not in actual
    assert "comprehension_case" not in sys.modules
    if one_shot:
        assert list(actual["rows"]) == []


def test_script_with_an_unusable_pragma_runs_as_plain_python(tmp_path):
    source = "# LUCEN START\nfor i in range(1, 5):\n    out[i] = out[i - 1] + 1\n# LUCEN END\n"
    path = tmp_path / "sequential.py"
    path.write_text("out = [1, 0, 0, 0, 0]\n" + source, encoding="utf-8")
    assert import_hook.rewrite_module(path.read_text(), str(path)).rewritten is None
    assert import_hook.run_path(str(path), "fallback_case")["out"] == [1, 2, 3, 4, 5]


def test_finder_honors_include_scope_and_ignores_other_roots(tmp_path, monkeypatch):
    config.set_active(config.Config(scope_include=("selected/*",)))
    finder = import_hook._Finder(str(tmp_path))
    assert not import_hook._in_scope("other/module.py")
    assert import_hook._in_scope("selected/module.py")
    module_spec = import_hook.importlib.machinery.ModuleSpec(
        "outside", None, origin=str(tmp_path.parent / "outside.py")
    )
    monkeypatch.setattr(
        import_hook.importlib.machinery.PathFinder, "find_spec", lambda *args: module_spec
    )
    assert finder.find_spec("outside") is None
    module_spec.origin = str(tmp_path / "other" / "module.py")
    assert finder.find_spec("outside") is None
