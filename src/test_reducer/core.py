"""The analysis pipeline.

    baseline ×N ──► mutants ──► kill matrix ──► minimal suite ──► verification ──► Report
    (outcome,       (AST ops,    (fork server,    (set cover over   (re-run the reduced
     duration,       TCE filter)  covering tests   killed mutants    suite on every mutant
     coverage,                    only, all of     + covered lines)  a removed test killed;
     flakiness)                   them)                              drop cells that don't
                                                                     reproduce and re-solve)
"""

from __future__ import annotations

import fnmatch
import hashlib
import importlib
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

from . import __version__, _git
from .config import Config, ConfigError
from .model import (
    BREAKS_IMPORT, ERROR, FAILING, FLAKY, KEPT, KILLED, NO_COVERAGE, NOT_RUN, REDUNDANT, SURVIVED, TIMEOUT,
    Mutant, Report, Summary, TestResult, short_nodeid,
)
from .mutation import SourceModule, get_operators
from .reduce import reduce_suite, requirement_sets
from .runner.pytest_runner import MutantJob, MutantOutcome, PytestRunner, default_python

Progress = Callable[..., None]
VERIFY_ROUNDS = 3


class AnalysisError(RuntimeError):
    pass


class Interrupted(AnalysisError):
    """Stopped during the mutant phase; ``report`` holds what was measured (``partial=True``)."""

    def __init__(self, report: Report):
        super().__init__("interrupted")
        self.report = report


def _noop(event: str, **data) -> None:
    pass


def _rel(path: str, root: Path) -> str:
    try:
        return Path(path).resolve().relative_to(root).as_posix()
    except ValueError:
        return Path(path).as_posix()


def analyze(config: Config, progress: Optional[Progress] = None) -> Report:
    """Run the full analysis and return a :class:`Report` (not yet saved)."""
    progress = progress or _noop
    started = time.monotonic()
    root = config.root
    for plugin in config.plugins:
        importlib.import_module(plugin)
    operators = get_operators(config.operators or None)
    files = config.source_files()
    if not files:
        raise AnalysisError("no Python source files found to mutate")
    python = config.python or default_python(root)
    runner = PytestRunner(root, python, config.pytest_args, config.tests,
                          isolate=config.isolate, source_files=[str(f) for f in files])
    warnings: List[str] = []
    stats: Dict[str, int] = {}
    interrupted = False
    try:
        runner.probe()
        tests, test_paths, global_lines = _baseline(runner, config, files, warnings, progress)
        passing = [t for t in tests.values() if t.passed]
        if config.since:
            _mark_candidates(config, tests, test_paths, warnings)
        mutants, modules, filtered = _generate(config, files, operators, passing, global_lines, warnings)
        todo = [m for m in mutants if not m.status]
        generated, reachable = len(mutants) + filtered, len(todo)
        if config.max_mutants and len(todo) > config.max_mutants:
            sample = {m.id for m in random.Random(config.seed).sample(todo, config.max_mutants)}
            dropped = len(todo) - len(sample)
            mutants = [m for m in mutants if m.status or m.id in sample]
            todo = [m for m in todo if m.id in sample]
            warnings.append(f"sampled {len(todo)} of {len(todo) + dropped} covered mutants (--max-mutants): "
                            "verdicts are approximate")

        order = {t.nodeid: i for i, t in enumerate(passing)}
        durations = {t.nodeid: t.duration for t in passing}
        overhead = max(0.5, getattr(runner, "baseline_wall", 1.0) - sum(durations.values()))

        def execute(m: Mutant, tests: List[str]) -> MutantOutcome:
            budget = sum(durations[t] for t in tests)
            timeout = 2 * overhead + config.timeout_grace + config.timeout_factor * budget
            module, index = modules[m.file], m.index
            src = runner.workdir / "mutants" / f"{re.sub(r'[^A-Za-z0-9]+', '_', m.id)}.py"
            src.parent.mkdir(exist_ok=True)
            src.write_text(module.mutant_source(index), encoding="utf-8")
            try:
                job = MutantJob(file=str(config.root / m.file), source=str(src),
                                scope=module.points[index].scope, tests=tests)
                out = runner.run_mutant(job, test_paths, timeout)
            finally:
                src.unlink()
            stats[out.mode] = stats.get(out.mode, 0) + 1
            return out

        # 3. Kill matrix ------------------------------------------------------
        fork = runner.use_fork and not config.isolate
        progress("mutants", generated=generated, filtered=filtered, reachable=reachable,
                 todo=len(todo), sampled=len(todo) < reachable, jobs=config.jobs,
                 mode="fork" if fork else "isolated",
                 estimate=estimate_seconds(todo, durations, overhead, config.jobs, fork))
        report: Optional[Report] = None
        try:
            for i, (m, out) in enumerate(_parallel(config.jobs, todo, lambda m: execute(m, m.covered_by)), 1):
                _record(m, out, order)
                progress("mutant_done", mutant=m, done=i, todo=len(todo))

            # 4. Reduce, then 5. verify and re-solve until the matrix is stable ----
            report = build_report(config, tests, mutants, warnings, python)
            if config.verify:
                report = _verify(config, report, tests, mutants, warnings, python, execute, progress)
        except KeyboardInterrupt:
            interrupted = True
            not_run = [m for m in mutants if not m.status]
            for m in not_run:
                m.status = NOT_RUN
            stage = "verification" if report is not None else "the mutant phase"
            warnings.append(f"PARTIAL: interrupted during {stage} ({len(not_run)} mutant(s) not run); "
                            "verdicts are incomplete, so `prune` and `pytest --reduced` refuse this report")
            report = build_report(config, tests, mutants, warnings, python)
            report.partial = True
            _finish(config, report, stats, filtered, started)
            raise Interrupted(report) from None
    finally:
        runner.cleanup(force=interrupted)

    _finish(config, report, stats, filtered, started)
    progress("done", report=report)
    return report


def _finish(config: Config, report: Report, stats: Dict[str, int], filtered: int, started: float) -> None:
    report.settings["execution"] = stats
    report.fingerprints = fingerprints(config, report)
    report.summary.mutants_filtered = filtered
    report.summary.elapsed = round(time.monotonic() - started, 2)


#: Rough cost of forking a warm pytest session and hot-patching one function.
FORK_COST = 0.05


def estimate_seconds(todo: List[Mutant], durations: Dict[str, float], overhead: float, jobs: int,
                     fork: bool) -> float:
    """Expected wall time of the kill-matrix phase: each mutant runs every test that reaches it.

    Import-time mutants always pay a fresh interpreter + collection (``overhead``). A lower
    bound: it assumes ``jobs`` workers scale perfectly, which heavy suites rarely do.
    """
    total = 0.0
    for m in todo:
        startup = FORK_COST if fork and not m.import_time else overhead
        total += startup + sum(durations[t] for t in m.covered_by)
    return total / max(1, jobs)


# --------------------------------------------------------------------------- #
def _parallel(jobs: int, items: List[Mutant], fn) -> Iterable[Tuple[Mutant, MutantOutcome]]:
    pool = ThreadPoolExecutor(max_workers=jobs)
    futures = {pool.submit(fn, m): m for m in items}
    try:
        for fut in as_completed(futures):
            yield futures[fut], fut.result()
    except BaseException:
        # Don't wait for running mutants: the caller's cleanup kills their processes.
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    pool.shutdown()


def _record(m: Mutant, out: MutantOutcome, order: Dict[str, int]) -> None:
    """Store an outcome. A test that could not import the mutated module is never a killer."""
    crashed = set(out.crashed)
    failed = set(out.killers) - crashed
    hung = set(out.timed_out) - crashed
    if out.invalid or out.error:
        m.status = ERROR
    elif failed:
        m.status = KILLED
    elif hung:
        m.status = TIMEOUT
    elif crashed:
        m.status = BREAKS_IMPORT
    else:
        m.status = SURVIVED
    m.killers = sorted(failed | hung, key=order.__getitem__)
    m.crashed = sorted(crashed, key=order.__getitem__)
    m.detail = out.status_detail


def _baseline(runner: PytestRunner, config: Config, files: List[Path], warnings: List[str],
              progress: Progress):
    """Run the suite N times with per-test coverage; flag tests whose outcome changes."""
    root = config.root
    tests: Dict[str, TestResult] = {}
    test_paths: Dict[str, str] = {}
    global_lines: Set[Tuple[str, int]] = set()
    outcomes: Dict[str, Set[str]] = {}
    wall = 0.0
    collect_errors = 0
    for run in range(config.baseline_runs):
        progress("baseline", run=run + 1, runs=config.baseline_runs, python=runner.python, files=len(files))
        base = runner.run(targets=[str(f) for f in files])
        wall = base.wall if run == 0 else min(wall, base.wall)
        collect_errors = max(collect_errors, len(base.collect_errors))
        if run == 0 and not base.results:
            raise AnalysisError("pytest collected no tests.\n\n" + base.output.strip()[-3000:])
        for nodeid, ev in base.results.items():
            outcomes.setdefault(nodeid, set()).add(ev["outcome"])
            lines = {_rel(p, root): ls for p, ls in (ev.get("lines") or {}).items()}
            t = tests.get(nodeid)
            if t is None:
                pinned = bool(ev.get("keep")) or any(fnmatch.fnmatch(nodeid, pat) for pat in config.keep)
                tests[nodeid] = TestResult(nodeid=nodeid, file=_rel(ev["path"], root), outcome=ev["outcome"],
                                           duration=round(ev.get("duration", 0.0), 6), lines=lines,
                                           pinned=pinned)
                test_paths[nodeid] = ev["path"]
            else:  # union of coverage across runs
                for f, ls in lines.items():
                    t.lines[f] = sorted(set(t.lines.get(f, [])) | set(ls))
        global_lines |= {(_rel(p, root), ln) for p, ls in base.global_lines.items() for ln in ls}
        if run == 0 and not any(ev["outcome"] == "passed" for ev in base.results.values()):
            raise AnalysisError("no test passes without mutations.\n\n" + base.output.strip()[-3000:])
    runner.baseline_wall = wall

    flaky = [n for n, seen in outcomes.items() if len(seen) > 1]
    for nodeid in flaky:
        tests[nodeid].outcome = FLAKY
    failing = [t for t in tests.values() if t.outcome not in ("passed", FLAKY)]
    if failing:
        names = ", ".join(t.nodeid for t in failing[:3]) + (", …" if len(failing) > 3 else "")
        warnings.append(f"{len(failing)} test(s) failed or were skipped in the baseline run; they are left "
                        f"untouched: {names}")
    if flaky:
        warnings.append(f"{len(flaky)} flaky test(s) changed outcome between baseline runs; they are left "
                        "untouched and never credited with kills")
    if collect_errors:
        warnings.append(f"{collect_errors} collection error(s) in the baseline run")
    passing = [t for t in tests.values() if t.passed]
    if not any(t.lines for t in passing) and not global_lines:
        warnings.append(
            "tests never executed the source files being mutated. If your package is installed "
            "into site-packages, reinstall it in editable mode (`pip install -e .`) or set --source."
        )
    progress("baseline_done", tests=len(tests), passing=len(passing), wall=wall, flaky=len(flaky))
    return tests, test_paths, global_lines


def _mark_candidates(config: Config, tests: Dict[str, TestResult], test_paths: Dict[str, str],
                     warnings: List[str]) -> None:
    changed = _git.changed_files(config.root, config.since)
    if changed is None:
        raise ConfigError(f"--since {config.since}: needs a git repository and an existing ref")
    changed_set = {os.path.realpath(p) for p in changed}
    for nodeid, t in tests.items():
        t.candidate = os.path.realpath(test_paths[nodeid]) in changed_set
    if not any(t.candidate for t in tests.values()):
        warnings.append(f"no test files changed since {config.since}: nothing to evaluate")


def _generate(config: Config, files: List[Path], operators, passing: List[TestResult],
              global_lines: Set[Tuple[str, int]], warnings: List[str]):
    """Mutants for every source file, with the tests that reach each one."""
    root = config.root
    order = {t.nodeid: i for i, t in enumerate(passing)}
    line_tests: Dict[Tuple[str, int], Set[str]] = {}
    for t in passing:
        for f, ls in t.lines.items():
            for ln in ls:
                line_tests.setdefault((f, ln), set()).add(t.nodeid)
    all_passing = [t.nodeid for t in passing]
    candidates = {t.nodeid for t in passing if t.candidate}
    mutants: List[Mutant] = []
    modules: Dict[str, SourceModule] = {}
    filtered = 0
    for f in files:
        rel = _rel(str(f), root)
        try:
            module = SourceModule(str(f), operators=operators)
        except (SyntaxError, UnicodeDecodeError) as exc:
            warnings.append(f"skipped {rel}: {exc}")
            continue
        modules[rel] = module
        wanted = []
        for p in module.points:
            # Only import-time code can be reached by importing; a function body runs only
            # when a test calls it, which per-test coverage records.
            import_time = p.scope is None and any((rel, ln) in global_lines for ln in p.lines)
            if import_time:
                covered = list(all_passing)
            else:
                covering: Set[str] = set()
                for ln in p.lines:
                    covering |= line_tests.get((rel, ln), set())
                covered = sorted(covering, key=order.__getitem__)
            if config.since and not candidates.intersection(covered):
                continue  # only mutants a changed test reaches can tell whether it adds anything
            wanted.append((p, covered, import_time))
        module.classify([p for p, _, _ in wanted])
        for p, covered, import_time in wanted:
            if p.redundancy:
                filtered += 1
                continue
            m = Mutant(id=f"{rel}#{p.index}", file=rel, index=p.index, line=p.line, col=p.col,
                       operator=p.operator, description=p.description, original=p.original,
                       replacement=p.replacement, lines=list(p.lines), covered_by=covered,
                       import_time=import_time)
            if not covered:
                m.status = NO_COVERAGE
            mutants.append(m)
    return mutants, modules, filtered


def _verify(config: Config, report: Report, tests: Dict[str, TestResult], mutants: List[Mutant],
            warnings: List[str], python: str, execute, progress: Progress) -> Report:
    """Confirm the reduced suite still kills every mutant a removed test killed.

    Cells that do not reproduce (flaky or order-dependent kills) are dropped
    from the matrix and the reduction is solved again, so no removal rests on
    an unrepeatable observation.
    """
    order = {nodeid: i for i, nodeid in enumerate(tests)}
    verified: Set[str] = set()
    unstable_total = 0
    for _ in range(VERIFY_ROUNDS):
        kept = {t.nodeid for t in report.kept}
        removed = {t.nodeid for t in report.redundant}
        todo = [m for m in mutants if m.status in (KILLED, TIMEOUT) and m.id not in verified
                and removed.intersection(m.killers)]
        work = [(m, [t for t in m.covered_by if t in kept]) for m in todo]
        work = [(m, ts) for m, ts in work if ts]
        if not work:
            break
        progress("verify", todo=len(work))
        unstable_round = 0
        jobs = {m.id: ts for m, ts in work}
        for m, out in _parallel(config.jobs, [m for m, _ in work], lambda m: execute(m, jobs[m.id])):
            reproduced = (set(out.killers) | set(out.timed_out)) - set(out.crashed)
            claimed = [k for k in m.killers if k in jobs[m.id]]
            lost = [k for k in claimed if k not in reproduced]
            if lost:
                unstable_round += len(lost)
                m.killers = [k for k in m.killers if k not in lost]
                if not m.killers:
                    m.status = SURVIVED
            else:
                verified.add(m.id)
        unstable_total += unstable_round
        report.summary.mutants_verified = len(verified)
        if not unstable_round:
            break
        report = build_report(config, tests, mutants, warnings, python)
    report.summary.mutants_verified = len(verified)
    report.summary.unstable_cells = unstable_total
    if unstable_total:
        warnings.append(f"{unstable_total} kill(s) did not reproduce on re-run and were discarded "
                        "(flaky or order-dependent tests)")
        report.warnings = list(warnings)
    progress("verify_done", verified=len(verified), unstable=unstable_total)
    return report


# --------------------------------------------------------------------------- #
def build_report(config: Config, tests: Dict[str, TestResult], mutants: List[Mutant],
                 warnings: List[str], python: str = "") -> Report:
    """Turn a kill matrix into a reduced suite with explanations."""
    root = config.root
    passing = [t for t in tests.values() if t.passed]
    kills: Dict[str, List[str]] = {t.nodeid: [] for t in passing}
    sole_killer: Dict[str, int] = {}
    for m in mutants:
        if m.status in (KILLED, TIMEOUT):
            for k in m.killers:
                if k in kills:
                    kills[k].append(m.id)
            if len(m.killers) == 1:
                sole_killer[m.killers[0]] = sole_killer.get(m.killers[0], 0) + 1
    lines = {t.nodeid: [f"{f}:{ln}" for f, ls in t.lines.items() for ln in ls] for t in passing}
    line_owner: Dict[str, List[str]] = {}
    for t, ls in lines.items():
        for ln in ls:
            line_owner.setdefault(ln, []).append(t)
    reqs = requirement_sets(kills, lines if config.keep_coverage else None)
    required = [t.nodeid for t in passing if t.pinned or not t.candidate]
    red = reduce_suite(reqs, {t.nodeid: t.duration for t in passing},
                       optimize=config.optimize, strategy=config.strategy, required=required)

    for t in tests.values():
        t.kills = kills.get(t.nodeid, [])
        t.covered_by, t.duplicate_of = [], None
        if t.outcome == FLAKY:
            t.status, t.reason = FLAKY, "outcome changed between baseline runs; not analysed"
        elif not t.passed:
            t.status, t.reason = FAILING, f"{t.outcome} in baseline run; not analysed"
    for nodeid in red.kept:
        t = tests[nodeid]
        t.status = KEPT
        sole = sole_killer.get(nodeid, 0)
        only_lines = sum(1 for ln in lines[nodeid] if len(line_owner[ln]) == 1)
        if t.pinned:
            t.reason = "pinned (@pytest.mark.keep or a `keep` pattern)"
        elif not t.candidate:
            t.reason = f"unchanged since {config.since}; not a candidate"
        elif sole:
            t.reason = f"essential: only test that kills {sole} mutant{'s' if sole != 1 else ''}"
        elif config.keep_coverage and only_lines:
            t.reason = f"essential: only test that runs {only_lines} line{'s' if only_lines != 1 else ''}"
        else:
            t.reason = f"kills {len(t.kills)} mutant{'s' if len(t.kills) != 1 else ''}; chosen for the minimal set"
    for nodeid in red.removed:
        t = tests[nodeid]
        t.status = REDUNDANT
        t.covered_by = red.covered_by.get(nodeid, [])
        t.duplicate_of = red.duplicate_of.get(nodeid)
        if not t.lines and not t.kills:
            t.reason = "kills 0 mutants and runs no source line (at most reads import-time values)"
        elif not t.kills:
            t.reason = "kills 0 mutants: assertions are missing or too weak"
        elif t.duplicate_of:
            t.reason = f"duplicate of {short_nodeid(t.duplicate_of, nodeid)} (same kills, same lines)"
        elif len(t.covered_by) == 1:
            t.reason = f"subsumed by {short_nodeid(t.covered_by[0], nodeid)}"
        else:
            t.reason = "covered by " + " + ".join(short_nodeid(c, nodeid) for c in t.covered_by)

    s = Summary()
    s.tests_total = len(tests)
    s.tests_passing = len(passing)
    s.tests_kept = len(red.kept)
    s.tests_redundant = len(red.removed)
    s.mutants_total = len(mutants)
    for m in mutants:
        if m.status == KILLED:
            s.mutants_killed += 1
        elif m.status == SURVIVED:
            s.mutants_survived += 1
        elif m.status == NO_COVERAGE:
            s.mutants_no_coverage += 1
        elif m.status == TIMEOUT:
            s.mutants_timeout += 1
        elif m.status == ERROR:
            s.mutants_error += 1
        elif m.status == BREAKS_IMPORT:
            s.mutants_breaks_import += 1
        elif m.status == NOT_RUN:
            s.mutants_not_run += 1
    s.duration_full = round(sum(t.duration for t in passing), 4)
    s.duration_kept = round(sum(tests[t].duration for t in red.kept), 4)

    return Report(
        root=str(root),
        sources=sorted({m.file for m in mutants}) or config.source_roots(),
        tests=tests,
        mutants=mutants,
        summary=s,
        duplicates=red.duplicates,
        settings={
            "operators": config.operators or [op.name for op in get_operators()],
            "keep_coverage": config.keep_coverage,
            "optimize": config.optimize,
            "strategy": config.strategy,
            "max_mutants": config.max_mutants,
            "since": config.since,
            "commit": _git.head(root),
            "python": os.path.relpath(python, root) if python and python.startswith(str(root)) else python,
        },
        warnings=list(warnings),
        tool_version=__version__,
        created=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def fingerprints(config: Config, report: Report) -> Dict[str, str]:
    """Content hashes of everything a verdict depends on (sources, tests, conftests)."""
    root = config.root
    paths: Set[Path] = {root / f for f in report.sources}
    for t in report.tests.values():
        test_file = root / t.file
        paths.add(test_file)
        d = test_file.parent
        while True:
            conftest = d / "conftest.py"
            if conftest.exists():
                paths.add(conftest)
            if d == root or root not in d.parents:
                break
            d = d.parent
    out = {}
    for p in sorted(paths):
        if p.is_file():
            out[_rel(str(p), root)] = _sha(p)
    return out


def save_report(report: Report, config: Config) -> Path:
    out = config.output_path
    out.mkdir(parents=True, exist_ok=True)
    gitignore = out / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text("# created by test-reducer\n*\n", encoding="utf-8")
    report.save(str(config.report_path))
    return config.report_path
