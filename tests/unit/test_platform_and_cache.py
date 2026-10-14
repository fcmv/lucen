from __future__ import annotations

import ast
from types import SimpleNamespace

import pytest

import lucen
from lucen import import_hook
from lucen.analysis.analyzer import _const_int
from lucen.analysis.scanner import parse_clause_text
from lucen.execution import affinity
from lucen.support import cache, config
from lucen.support.errors import (
    ErrorsMode,
    clear_fallback_report,
    get_fallback_report,
    set_errors_mode,
)


@pytest.fixture(autouse=True)
def clean_state():
    previous = config.active()
    config.set_active(config.Config())
    clear_fallback_report()
    yield
    lucen.deactivate()
    clear_fallback_report()
    config.set_active(previous)


@pytest.mark.parametrize(
    "clause, expected",
    [("compact", {0, 1}), ("scatter", {0, 4}), ("explicit(cores=[1, 3])", {1, 3})],
)
def test_affinity_honors_the_requested_core_layout(monkeypatch, clause, expected):
    applied = []
    monkeypatch.setattr(affinity.os, "cpu_count", lambda: 8)
    monkeypatch.setattr(
        affinity.os,
        "sched_setaffinity",
        lambda pid, cores: applied.append((pid, cores)),
        raising=False,
    )
    spec = SimpleNamespace(
        clauses=parse_clause_text("affinity=" + clause), filename="job.py", line=1
    )
    affinity._apply_affinity(spec, 2)
    assert applied == [(0, expected)]


@pytest.mark.parametrize("unsupported", [False, True])
def test_unavailable_affinity_reports_fallback_without_changing_results(monkeypatch, unsupported):
    set_errors_mode(ErrorsMode.REPORT)
    spec = SimpleNamespace(clauses=parse_clause_text("affinity=compact"), filename="job.py", line=1)
    if unsupported:
        monkeypatch.delattr(affinity.os, "sched_setaffinity", raising=False)
    else:

        def denied(pid, cores):
            raise OSError("denied")

        monkeypatch.setattr(affinity.os, "sched_setaffinity", denied, raising=False)
    affinity._apply_affinity(spec, 2)
    assert get_fallback_report()[-1].error == "AffinityUnsupported"


def test_cache_corruption_is_a_miss(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "_DISABLED", False)
    root, name, source = str(tmp_path), "job.py", "result = 1"
    cache.store(root, name, source, cache.Entry(None, []))
    assert cache.load(root, name, source) == cache.Entry(None, [])
    path = tmp_path / cache._DIR_NAME / ("job." + cache._key(source) + ".plxc")
    path.write_bytes(b"corrupt")
    assert cache.load(root, name, source) is None


@pytest.mark.parametrize(
    "text",
    [
        "[limits]\nunknown = 1\n",
        "[trust]\nunknown = true\n",
        "[trust]\ncallables = 3\n",
        "[trust]\ncallables = [3]\n",
    ],
)
def test_invalid_configuration_cannot_silently_weaken_limits_or_trust(tmp_path, text):
    from lucen.support.errors import ClauseValueError

    path = tmp_path / "lucen.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ClauseValueError):
        config.load(str(path))


def test_ci_mode_requires_strict_classification_and_disallows_exceptions(tmp_path):
    path = tmp_path / "lucen.toml"
    path.write_text('[strict]\nci_mode = true\nallow = ["unprofitable"]\n', encoding="utf-8")
    loaded = config.load(str(path))
    assert loaded.strict_default
    assert loaded.strict_allow == frozenset()


def test_configuration_discovery_stops_at_the_filesystem_root(monkeypatch):
    monkeypatch.setattr(config.os.path, "isfile", lambda path: False)
    assert config.discover() is None


def test_failed_cache_replace_removes_the_temporary_file(tmp_path, monkeypatch):
    def denied(source, destination):
        raise OSError("read-only cache")

    monkeypatch.setattr(cache.os, "replace", denied)
    cache.store(str(tmp_path), "job.py", "result = 1", cache.Entry(None, []))
    assert list((tmp_path / cache._DIR_NAME).iterdir()) == []


def test_cache_cleanup_failure_does_not_break_execution(tmp_path, monkeypatch):
    def denied(*args):
        raise OSError("denied")

    monkeypatch.setattr(cache.os, "replace", denied)
    monkeypatch.setattr(cache.os, "unlink", denied)
    cache.store(str(tmp_path), "job.py", "result = 1", cache.Entry(None, []))
    assert len(list((tmp_path / cache._DIR_NAME).glob("*.tmp"))) == 1


@pytest.mark.parametrize(
    "expression, expected",
    [
        ("3 + 4", 7),
        ("9 - 2", 7),
        ("3 * 4", 12),
        ("2 ** 3", 8),
        ("2 << 3", 16),
        ("9 // 2", 4),
        ("9 // 0", None),
        ("2 ** 64", None),
        ("2 ** 63 + 1", None),
        ("x + 1", None),
        ("3 / 2", None),
        ("-x", None),
    ],
)
def test_static_integer_evaluation_stays_bounded(expression, expected):
    assert _const_int(ast.parse(expression, mode="eval").body) == expected


def test_activation_rejects_unknown_or_unavailable_experiments(monkeypatch):
    with pytest.raises(ValueError, match="unknown experimental"):
        lucen.activate(["absent"])
    monkeypatch.setattr(lucen, "_AVAILABLE_EXPERIMENTAL", frozenset())
    with pytest.raises(ValueError, match="not available"):
        lucen.activate(["early_exit"])


def test_collected_errors_are_exposed_through_the_public_api():
    from lucen.execution import dispatch

    key = ("job.py", 1)
    previous = dispatch._collected
    try:
        dispatch._collected = {key: [(2, ValueError("row"))]}
        assert lucen.get_collected_errors(key)[0][0] == 2
        assert key in lucen.get_collected_errors()
    finally:
        dispatch._collected = previous


def test_uninstall_tolerates_a_finder_removed_by_another_import_hook():
    import_hook.install(".")
    finder = import_hook._finder
    import_hook.sys.meta_path.remove(finder)
    import_hook.uninstall()
    assert import_hook._finder is None
