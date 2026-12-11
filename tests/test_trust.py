"""Trust gates: the reduction must never claim more than it measured."""

import subprocess
import sys

import pytest

from test_reducer import analyze
from test_reducer.core import save_report
from test_reducer.model import FLAKY, KEPT, REDUNDANT

LIB = '''
    def grade(score):
        if score >= 90:
            return "A"
        if score >= 50:
            return "pass"
        return "fail"


    def double(x):
        return x * 2
'''

TESTS = '''
    import pytest
    from lib import double, grade


    def test_a():
        assert grade(95) == "A"


    def test_a_again():
        assert grade(99) == "A"


    def test_pass():
        assert grade(70) == "pass"


    def test_fail():
        assert grade(10) == "fail"


    @pytest.mark.keep
    def test_double_smoke():
        double(2)


    def test_double():
        assert double(3) == 6
'''


def _matrix(report):
    return {(m.file, m.line, m.original, m.replacement): (m.status, tuple(m.killers)) for m in report.mutants}


def test_fork_server_and_isolated_subprocesses_agree(make_project, config_for):
    root = make_project({"lib.py": LIB, "tests/test_lib.py": TESTS})
    fast = analyze(config_for(root))
    slow = analyze(config_for(root, isolate=True))
    assert fast.settings["execution"].get("fork", 0) > 0
    assert set(slow.settings["execution"]) == {"isolated"}
    assert _matrix(fast) == _matrix(slow)
    assert fast.summary.mutants_killed > 0


def test_pinned_tests_are_never_removed(make_project, config_for):
    root = make_project({"lib.py": LIB, "tests/test_lib.py": TESTS})
    report = analyze(config_for(root))
    smoke = report.tests["tests/test_lib.py::test_double_smoke"]
    assert smoke.pinned and smoke.status == KEPT and smoke.reason.startswith("pinned")
    # Without the pin the same assertion-free test is redundant.
    report = analyze(config_for(root, keep=["*::test_a_again"]))
    assert report.tests["tests/test_lib.py::test_a_again"].status == KEPT


def test_flaky_tests_are_left_alone(make_project, config_for):
    flaky = '''
        from pathlib import Path
        from lib import grade

        def test_flaky(tmp_path_factory):
            marker = Path(__file__).with_name(".ran")
            first = not marker.exists()
            marker.write_text("x")
            assert first
            assert grade(95) == "A"

        def test_a():
            assert grade(95) == "A"
    '''
    root = make_project({"lib.py": LIB, "tests/test_flaky.py": flaky})
    report = analyze(config_for(root, baseline_runs=2))
    t = report.tests["tests/test_flaky.py::test_flaky"]
    assert t.status == FLAKY and t.kills == []
    assert any("flaky" in w for w in report.warnings)


def _git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@example.com", "HOME": str(root), "PATH": "/usr/bin:/bin"})


@pytest.mark.skipif(subprocess.run(["git", "--version"], capture_output=True).returncode != 0, reason="no git")
def test_since_only_judges_changed_tests(make_project, config_for, capsys):
    root = make_project({"lib.py": LIB, "tests/test_lib.py": TESTS})
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    # A new file of agent-written tests: one adds nothing, one catches a new bug.
    (root / "tests" / "test_new.py").write_text(
        "from lib import grade\n\n"
        "def test_a_copy():\n    assert grade(91) == 'A'\n\n"
        "def test_boundary():\n    assert grade(90) == 'A'\n"
    )
    report = analyze(config_for(root, since="main"))
    status = {n.split("::")[1]: t.status for n, t in report.tests.items()}
    # Old tests are never judged, even the redundant ones.
    assert status["test_a_again"] == KEPT and status["test_double_smoke"] == KEPT
    assert status["test_a_copy"] == REDUNDANT
    assert status["test_boundary"] == KEPT
    assert report.settings["since"] == "main"

    from test_reducer.cli import main
    assert main(["--root", str(root), "--python", sys.executable, "-q", "--since", "main"]) == 0
    assert "1 of 2 tests changed since main add nothing" in capsys.readouterr().out


def _pytest(root, *args):
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args],
                          cwd=root, capture_output=True, text=True)
    return proc.stdout


def test_reduced_falls_back_to_full_suite_when_code_changed(make_project, config_for):
    root = make_project({"lib.py": LIB, "tests/test_lib.py": TESTS})
    config = config_for(root)
    report = analyze(config)
    save_report(report, config)
    redundant = report.summary.tests_redundant
    assert redundant > 0
    assert f"{redundant} deselected" in _pytest(root, "--reduced")

    # A changed test file: its tests all run again.
    path = root / "tests" / "test_lib.py"
    path.write_text(path.read_text() + "\n\ndef test_new():\n    assert True\n")
    assert "deselected" not in _pytest(root, "--reduced")
    path.write_text(path.read_text().replace("\n\ndef test_new():\n    assert True\n", ""))
    assert f"{redundant} deselected" in _pytest(root, "--reduced")

    # Changed source code: the reduction is stale, run everything and say so.
    lib = root / "lib.py"
    lib.write_text(lib.read_text().replace("x * 2", "x + x"))
    out = _pytest(root, "--reduced")
    assert "deselected" not in out and "FULL suite" in out


def test_interrupted_run_saves_a_partial_report_that_is_never_acted_on(make_project, monkeypatch, tmp_path):
    import test_reducer.core as core
    from test_reducer.cli import EXIT_ERROR, EXIT_INTERRUPTED, main
    from test_reducer.model import NOT_RUN, Report

    root = make_project({"lib.py": LIB, "tests/test_lib.py": TESTS})
    record, calls = core._record, []

    def interrupt_on_third(m, out, order):
        calls.append(m.id)
        if len(calls) == 3:
            raise KeyboardInterrupt
        record(m, out, order)

    monkeypatch.setattr(core, "_record", interrupt_on_third)
    extra = tmp_path / "out.json"
    code = main(["--root", str(root), "--python", sys.executable, "-q", "-j", "1", "--json", str(extra)])
    assert code == EXIT_INTERRUPTED

    report = Report.load(str(root / ".test-reducer" / "report.json"))
    assert report.partial and Report.load(str(extra)).partial
    statuses = [m.status for m in report.mutants]
    assert statuses.count(NOT_RUN) == report.summary.mutants_not_run > 0
    assert any("PARTIAL" in w for w in report.warnings)
    assert main(["prune", "--root", str(root), "--write"]) == EXIT_ERROR
    out = _pytest(root, "--reduced")
    assert "deselected" not in out and "FULL suite" in out


def test_estimate_charges_startup_per_mutant_and_every_covering_test():
    from test_reducer.core import FORK_COST, estimate_seconds
    from test_reducer.model import Mutant

    def mutant(covered, import_time=False):
        return Mutant(id="m", file="a.py", index=0, line=1, col=0, operator="op", description="",
                      original="a", replacement="b", covered_by=covered, import_time=import_time)

    durations = {"t1": 1.0, "t2": 3.0}
    todo = [mutant(["t1", "t2"]), mutant(["t1"], import_time=True)]
    # The import-time mutant needs a fresh interpreter (overhead 2s) even in fork mode.
    assert estimate_seconds(todo, durations, overhead=2.0, jobs=2, fork=True) == pytest.approx(
        (FORK_COST + 4.0 + 2.0 + 1.0) / 2)
    assert estimate_seconds(todo, durations, overhead=2.0, jobs=1, fork=False) == pytest.approx(2.0 + 4.0 + 2.0 + 1.0)
