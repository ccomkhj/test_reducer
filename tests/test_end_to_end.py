"""One realistic project through the whole pipeline: run -> report -> pytest --reduced -> prune."""

import subprocess
import sys

from test_reducer.cli import main
from test_reducer.model import BREAKS_IMPORT, NO_COVERAGE, TIMEOUT, Report

PROJECT = {
    "calc.py": '''
        MODE = "fast"
        if not MODE:
            raise RuntimeError("MODE must be set")

        LIMIT = 10


        def clamp(x):
            if x > LIMIT:
                return LIMIT
            return x


        def countdown(n):
            steps = 0
            while n > 0:
                n -= 1
                steps += 1
            return steps


        def never_called(s):
            if s.endswith("Z"):
                s = s[:-1]
            return s
    ''',
    "tests/test_calc.py": '''
        from calc import clamp, countdown


        def test_clamp_high():
            assert clamp(11) == 10


        def test_clamp_high_again():
            assert clamp(50) == 10


        def test_clamp_low():
            assert clamp(3) == 3


        def test_clamp_runs():
            clamp(3)


        def test_countdown():
            assert countdown(3) == 3
    ''',
    "pyproject.toml": '''
        [tool.test-reducer]
        timeout-grace = 1.0
    ''',
}


def _pytest(root, *args):
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args],
                          cwd=root, capture_output=True, text=True)
    return proc.stdout.strip().splitlines()[-1]


def test_full_workflow(make_project, capsys, monkeypatch):
    root = make_project(PROJECT)
    monkeypatch.chdir(root)  # a mutant of test-reducer itself must never write into the repo
    assert main(["--root", str(root), "--python", sys.executable, "-q", "-j", "4"]) == 0
    console = capsys.readouterr().out
    assert "5 → 3 tests" in console

    report = Report.load(str(root / ".test-reducer" / "report.json"))
    assert report.sources == ["calc.py"]  # auto-detected; tests/ excluded
    by_text = {(m.original, m.replacement): m for m in report.mutants}

    # Module-level code is "covered" by every test, but breaking the import credits none of them
    # and is left out of the score.
    broken = by_text[('"fast"', "''")]
    assert broken.status == BREAKS_IMPORT and broken.import_time and broken.id == "calc.py#0"
    assert broken.killers == [] and len(broken.crashed) == 5
    assert by_text[("not MODE", "MODE")].detail == "breaks import/collection"
    assert report.summary.mutants_breaks_import >= 2
    assert all(not set(m.killers) & set(m.crashed) for m in report.mutants)
    assert by_text[('"MODE must be set"', "''")].status == NO_COVERAGE
    # A function no test calls is not covered, although its `def` line runs at import.
    uncalled = [m for m in report.mutants if m.line >= 22]
    assert uncalled and {m.status for m in uncalled} == {NO_COVERAGE}
    assert not any(m.import_time for m in uncalled)
    # An infinite loop is blamed on the test that hung.
    hang = by_text[("n -= 1", "n += 1")]
    assert hang.status == TIMEOUT and hang.killers == ["tests/test_calc.py::test_countdown"]
    # `clamp(10)` is never tested, so the boundary mutant survives.
    assert [m.replacement for m in report.survived] == ["x >= LIMIT"]

    redundant = {t.nodeid.split("::")[1]: t.reason for t in report.redundant}
    assert redundant == {
        "test_clamp_high_again": "duplicate of test_clamp_high (same kills, same lines)",
        "test_clamp_runs": "kills 0 mutants: assertions are missing or too weak",
    }

    assert main(["report", "--root", str(root), "-f", "agent"]) == 0
    assert "`x > LIMIT` → `x >= LIMIT`" in capsys.readouterr().out

    assert _pytest(root, "--reduced").startswith("3 passed, 2 deselected")

    assert main(["prune", "--root", str(root), "--write"]) == 0
    source = (root / "tests" / "test_calc.py").read_text()
    assert "test_clamp_runs" not in source and "test_clamp_high_again" not in source
    assert _pytest(root).startswith("3 passed")
