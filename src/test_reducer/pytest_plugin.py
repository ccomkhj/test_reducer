"""``pytest --reduced``: run only the tests test-reducer kept.

Registered through the ``pytest11`` entry point, so it is available as soon as
test-reducer is installed. It does nothing unless ``--reduced`` is passed.

Safety rules (a reduction is a snapshot; code moves on):

* tests that did not exist at analysis time always run;
* if a source file or a conftest changed since the analysis, nothing is
  deselected and a warning asks you to re-run ``test-reducer``;
* if a test file changed, every test in that file runs.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest


def pytest_addoption(parser):
    group = parser.getgroup("test-reducer")
    group.addoption(
        "--reduced", action="store_true", default=False,
        help="run only the minimal test set computed by `test-reducer` (deselect redundant tests)",
    )
    group.addoption(
        "--reduced-report", default=None, metavar="PATH",
        help="report to use with --reduced (default: .test-reducer/report.json)",
    )


def pytest_configure(config):
    config.addinivalue_line("markers", "keep: test-reducer never marks this test redundant")


def _sha(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        return "missing"


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(session, config, items):
    if not config.getoption("reduced"):
        return
    path = config.getoption("reduced_report")
    report = Path(path) if path else Path(config.rootpath) / ".test-reducer" / "report.json"
    if not report.exists():
        raise pytest.UsageError(f"--reduced: {report} not found; run `test-reducer` first")
    data = json.loads(report.read_text(encoding="utf-8"))
    reporter = config.pluginmanager.get_plugin("terminalreporter")
    if data.get("partial"):
        if reporter:
            reporter.write_line("test-reducer: the last analysis was interrupted (partial report); running the "
                                "FULL suite. Run `test-reducer` to completion to enable --reduced.", yellow=True)
        return
    root = Path(data.get("root") or config.rootpath)
    test_files = {t["file"] for t in data["tests"].values()}
    changed = [rel for rel, digest in data.get("fingerprints", {}).items() if _sha(root / rel) != digest]
    stale_code = [rel for rel in changed if rel not in test_files or rel.endswith("conftest.py")]
    if stale_code:
        if reporter:
            reporter.write_line(
                f"test-reducer: {len(stale_code)} source/conftest file(s) changed since the analysis "
                f"({', '.join(stale_code[:3])}{', …' if len(stale_code) > 3 else ''}); "
                "running the FULL suite. Re-run `test-reducer` to refresh.",
                yellow=True,
            )
        return
    changed_tests = set(changed)
    redundant = {
        nodeid for nodeid, t in data["tests"].items()
        if t.get("status") == "redundant" and t["file"] not in changed_tests
    }
    keep, drop = [], []
    for item in items:
        (drop if item.nodeid in redundant else keep).append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = keep


def pytest_report_header(config):
    if config.getoption("reduced"):
        return "test-reducer: running the reduced suite (--reduced)"
