from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

import lucen
from lucen.cli import explain, main, profile
from lucen.execution import dispatch
from lucen.support import config
from lucen.support.errors import ErrorsMode, IllegalSyntaxInBlockError, set_errors_mode

MAP = (
    "# LUCEN START calibrate=false\nfor i in range(len(xs)):\n    ys[i] = xs[i] * 2\n# LUCEN END\n"
)


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    previous = config.active()
    config.set_active(config.Config())
    dispatch.reset_runtime_state()
    monkeypatch.setattr(sys, "path", list(sys.path))
    yield
    lucen.deactivate()
    dispatch.reset_runtime_state()
    config.set_active(previous)


def test_cli_without_a_command_prints_help(capsys):
    assert main([]) == 0
    assert "explain" in capsys.readouterr().out


def test_explain_reports_missing_files_and_invalid_clauses(tmp_path, capsys):
    assert main(["explain", str(tmp_path / "absent.py")]) == 1
    assert "cannot read" in capsys.readouterr().out
    path = tmp_path / "invalid.py"
    path.write_text(MAP.replace("calibrate=false", "backend=absent"), encoding="utf-8")
    assert main(["explain", str(path)]) == 1
    assert "error:" in capsys.readouterr().out


@pytest.mark.parametrize("baseline", [None, "absent.json", "malformed.json"])
def test_strict_explain_requires_a_readable_json_baseline(tmp_path, capsys, baseline):
    script = tmp_path / "job.py"
    script.write_text(MAP, encoding="utf-8")
    args = ["explain", str(script), "--strict"]
    if baseline:
        path = tmp_path / baseline
        if baseline == "malformed.json":
            path.write_text("{invalid", encoding="utf-8")
        args.extend(("--baseline", str(path)))
    assert main(args) == 2
    output = capsys.readouterr().out
    assert ("requires --baseline" if baseline is None else "cannot load baseline") in output


def test_baseline_comparison_detects_added_blocks():
    current = explain.build_report(MAP, "job.py")
    assert explain.compare_to_baseline(current, {"blocks": []}) == ["block count changed: 0 -> 1"]


def test_explain_reports_free_threaded_mode_and_explicit_sequential_choice(monkeypatch):
    monkeypatch.setattr(sys, "_is_gil_enabled", lambda: False, raising=False)
    assert explain.interpreter_mode() == "free_threaded"
    report = explain.build_report(
        MAP.replace("calibrate=false", "calibrate=false, backend=sequential"), "job.py"
    )
    assert report["blocks"][0]["backend"].startswith("SEQUENTIAL")


@pytest.mark.parametrize("encoding", ["ascii", "absent-codec"])
def test_report_marks_fall_back_for_limited_output_encodings(monkeypatch, encoding):
    monkeypatch.setattr(explain.sys, "stdout", SimpleNamespace(encoding=encoding))
    assert explain._marks() == ("+", "x")


def test_text_report_distinguishes_static_and_runtime_profitability():
    source = MAP.replace("calibrate=false", "").replace("range(len(xs))", "range(10)")
    text = explain.render_text(explain.build_report(source, "job.py"))
    assert "predicted unprofitable" in text
    assert "calibrate=false" in text
    parallel = explain.render_text(
        explain.build_report(MAP.replace("calibrate=false", ""), "job.py")
    )
    assert "decided at runtime" in parallel


def test_codegen_refusal_never_predicts_parallel_execution(monkeypatch):
    from lucen import codegen
    from lucen.analysis.rewriter import analyze_source
    from lucen.analysis.scanner import scan_source
    from lucen.analysis.selector import select

    analysis = analyze_source(MAP, scan_source(MAP, "job.py"), "job.py")[0]
    decision = select(analysis)

    def reject(*args):
        raise IllegalSyntaxInBlockError("unsupported body")

    monkeypatch.setattr(codegen, "generate", reject)
    assert explain._predicted_backend(analysis, decision) == "sequential"
    monkeypatch.setattr(codegen, "generate", lambda *args: None)
    assert explain._predicted_backend(analysis, decision) == "sequential"


@pytest.mark.parametrize("command", ["run", "profile"])
def test_script_exit_status_and_arguments_are_preserved(tmp_path, capsys, command):
    script = tmp_path / "exit_job.py"
    script.write_text(
        "import sys\nassert sys.argv[1:] == ['arg']\nraise SystemExit(7)\n", encoding="utf-8"
    )
    original = sys.argv
    assert main([command, str(script), "arg"]) == 7
    assert sys.argv is original
    if command == "profile":
        assert "Blocks dispatched: 0" in capsys.readouterr().out


def test_live_profile_starts_a_monitor_and_stops_it_when_the_script_exits(tmp_path, monkeypatch):
    started = []

    def thread(**kwargs):
        started.append(kwargs)
        return SimpleNamespace(start=lambda: None)

    monkeypatch.setattr(profile.threading, "Thread", thread)
    script = tmp_path / "plain.py"
    script.write_text("answer = 42\n", encoding="utf-8")
    assert main(["profile", str(script), "--live"]) == 0
    assert len(started) == 1
    assert started[0]["target"] is profile._live_loop
    assert started[0]["args"][0].is_set()


def test_live_monitor_reports_completed_chunks_and_obeys_stop(monkeypatch, capsys):
    states = iter(({}, {("job.py", 1): {"chunks": 3}, ("job.py", 4): {"chunks": 4}}))
    waits = iter((False, False, True))
    monkeypatch.setattr(dispatch, "get_block_stats", lambda: next(states))
    stop = SimpleNamespace(wait=lambda timeout: next(waits))
    profile._live_loop(stop)
    assert "2 block(s), 7 chunk(s) completed" in capsys.readouterr().err


def test_profile_renders_fallbacks_and_unprobed_blocks():
    set_errors_mode(ErrorsMode.REPORT)
    stats = dispatch._fresh_stats()
    stats["backend"] = "sequential"
    stats["sequential_runs"] = 1
    fallback = SimpleNamespace(error="Unprofitable", file="job.py", line=1, message="too small")
    report = profile._build_report("job.py", 0.0, 0.0, {("job.py", 1): stats}, [fallback])
    output = profile._render(report, True)
    assert report["parent_cpu_ratio"] is None
    assert "Unprofitable: too small" in output
    assert "not probed" in output
