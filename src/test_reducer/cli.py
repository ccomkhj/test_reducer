"""Command-line interface.

    test-reducer                 analyse the project in the current directory
    test-reducer report -f md    re-render the last analysis (console/markdown/json/agent)
    test-reducer prune [--write] delete redundant tests (dry run by default)
    test-reducer operators       list mutation operators
"""

from __future__ import annotations

import argparse
import os
import shlex
import signal
import sys
import time
from pathlib import Path
from typing import List, Optional

from . import __version__
from ._term import Style, plural, seconds, use_color

COMMANDS = ("run", "report", "prune", "operators")
EXIT_OK, EXIT_FAIL_UNDER, EXIT_ERROR, EXIT_INTERRUPTED = 0, 1, 2, 130
#: Above this estimated mutant-phase time, suggest ways to make the run smaller.
SLOW_RUN_SECONDS = 600


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="test-reducer",
        description="Mutation-guided test suite reduction: keep the tests that catch bugs, drop the rest.",
        epilog="Run `test-reducer <command> -h` for command options. Default command: run.",
    )
    p.add_argument("--version", action="version", version=f"test-reducer {__version__}")
    sub = p.add_subparsers(dest="command", metavar="command")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default=".", help="project directory (default: current directory)")

    run = sub.add_parser("run", parents=[common], help="analyse the test suite (default)")
    run.add_argument("tests", nargs="*", help="test files/directories (default: pytest's discovery)")
    run.add_argument("-s", "--source", action="append", metavar="PATH",
                     help="source package/module to mutate (repeatable; default: auto-detect)")
    run.add_argument("--exclude", action="append", metavar="GLOB", help="skip source files matching GLOB")
    run.add_argument("--operators", metavar="LIST", help="comma-separated mutation operators (see `operators`)")
    run.add_argument("--plugin", action="append", dest="plugins", metavar="MODULE",
                     help="import MODULE to register custom operators/reporters")
    run.add_argument("--python", help="interpreter with your project's dependencies (default: active venv, ./.venv, or this one)")
    run.add_argument("--pytest-args", metavar="ARGS", help='extra pytest arguments, e.g. "-m \'not slow\'"')
    run.add_argument("-j", "--jobs", type=int, help="parallel workers (default: CPU count)")
    run.add_argument("--optimize", choices=("count", "time"),
                     help=f"minimise the number of tests or the total test time (default: {_default('optimize')})")
    run.add_argument("--keep-coverage", action=argparse.BooleanOptionalAction, default=None,
                     help="also keep every source line covered (default: on)")
    run.add_argument("--max-mutants", type=int, metavar="N", help="analyse a random sample of N mutants (quick look)")
    run.add_argument("--seed", type=int, help=f"random seed for --max-mutants (default: {_default('seed')})")
    run.add_argument("--since", metavar="REF", help="PR mode: only judge tests in files changed since git REF (e.g. main)")
    run.add_argument("--keep", action="append", metavar="GLOB", help="never remove tests whose node id matches GLOB")
    run.add_argument("--isolate", action="store_true", default=None,
                     help="run each mutant in a fresh process instead of the fork server (slower, safest)")
    run.add_argument("--verify", action=argparse.BooleanOptionalAction, default=None,
                     help="re-run the reduced suite on mutants removed tests killed (default: on)")
    run.add_argument("--baseline-runs", type=int, metavar="N",
                     help=f"baseline repetitions for flaky-test detection (default: {_default('baseline_runs')})")
    run.add_argument("--timeout-factor", type=float,
                     help=f"mutant timeout as a multiple of the normal test time (default: {_default('timeout_factor')})")
    run.add_argument("--fail-under", type=float, metavar="SCORE", help="exit with 1 if the mutation score is below SCORE")
    run.add_argument("--markdown", metavar="FILE", help="also write a Markdown report to FILE")
    run.add_argument("--json", metavar="FILE", help="also write the JSON report to FILE")
    run.add_argument("--all", action="store_true", help="list every test and mutant in the console report")
    run.add_argument("-q", "--quiet", action="store_true", help="no progress output")

    rep = sub.add_parser("report", parents=[common], help="re-render the last analysis")
    rep.add_argument("-f", "--format", default="console", help="console, markdown, json or agent")
    rep.add_argument("-o", "--output", metavar="FILE", help="write to FILE instead of stdout")
    rep.add_argument("--all", action="store_true", help="do not truncate lists")

    pr = sub.add_parser("prune", parents=[common], help="delete redundant tests (dry run unless --write)")
    pr.add_argument("--write", action="store_true", help="modify the test files")
    pr.add_argument("--quiet", "-q", action="store_true", help="print a summary instead of the diff")
    pr.add_argument("--force", action="store_true", help="--write even if the test files have uncommitted changes")

    sub.add_parser("operators", help="list mutation operators")
    return p


def _default(name: str):
    from .config import Config

    return Config.__dataclass_fields__[name].default


def _sigterm(signum, frame):
    raise KeyboardInterrupt  # CI timeouts and `timeout` send SIGTERM: save a partial report too


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or (argv[0] not in COMMANDS and argv[0] not in ("-h", "--help", "--version")):
        argv.insert(0, "run")
    args = _parser().parse_args(argv)
    try:
        signal.signal(signal.SIGTERM, _sigterm)
    except ValueError:  # not the main thread (e.g. embedded): leave signals alone
        pass
    try:
        return {"run": cmd_run, "report": cmd_report, "prune": cmd_prune, "operators": cmd_operators}[args.command](args)
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return EXIT_INTERRUPTED


# --------------------------------------------------------------------------- #
def _error(msg: str) -> int:
    st = Style(use_color(sys.stderr))
    print(st("error: ", "red", "bold") + msg, file=sys.stderr)
    return EXIT_ERROR


class ProgressPrinter:
    def __init__(self, quiet: bool):
        self.quiet = quiet
        self.tty = sys.stderr.isatty()
        self.st = Style(use_color(sys.stderr))
        self.counts = {"killed": 0, "survived": 0, "other": 0}
        self.start = time.monotonic()
        self._last_pct = -1
        self._last_print = 0.0

    def _line(self, text: str) -> None:
        if not self.quiet:
            print(text, file=sys.stderr, flush=True)

    def __call__(self, event: str, **d) -> None:
        st = self.st
        if event == "baseline":
            runs = f" ({d['run']}/{d['runs']})" if d["runs"] > 1 else ""
            self._line(st("▸ ", "cyan") + f"baseline{runs}: running your tests with per-test coverage "
                       + st(f"({plural(d['files'], 'source file')}, python: {d['python']})", "dim"))
        elif event == "baseline_done":
            flaky = st(f", {d['flaky']} flaky", "yellow") if d.get("flaky") else ""
            self._line(st("▸ ", "cyan") + f"baseline: {d['passing']}/{d['tests']} tests pass{flaky} "
                       + st(f"({seconds(d['wall'])})", "dim"))
        elif event == "mutants":
            self.total = d["todo"]
            self.start = time.monotonic()
            self.counts = {"killed": 0, "survived": 0, "other": 0}
            parts = [f"{d['generated']} generated"]
            if d["filtered"]:
                parts.append(f"{d['filtered']} equivalent/duplicate skipped")
            parts.append(f"{d['reachable']} reached by tests")
            if d["sampled"]:
                parts.append(f"sampled {d['todo']}")
            self._line(st("▸ ", "cyan") + "mutants: " + " · ".join(parts) + " "
                       + st(f"→ {plural(d['jobs'], 'worker')}, {d['mode']} mode, "
                            f"at least {seconds(d['estimate'])}", "dim"))
            if d["estimate"] > SLOW_RUN_SECONDS:
                self._line(st("  ! this will take a while; for a quicker look use --since <ref> (only tests a PR "
                              "changed), --max-mutants N, or narrow --source / test paths", "yellow"))
        elif event == "verify":
            if self.tty and not self.quiet:
                print(file=sys.stderr)
            self.total = d["todo"]
            self.start = time.monotonic()
            self.counts = {"killed": 0, "survived": 0, "other": 0}
            self._line(st("▸ ", "cyan") + f"verify: re-running the reduced suite on {plural(d['todo'], 'mutant')} "
                       "that removed tests killed")
        elif event == "verify_done":
            pass
        elif event in ("mutant_done",):
            m = d["mutant"]
            key = "killed" if m.status in ("killed", "timeout") else "survived" if m.status == "survived" else "other"
            self.counts[key] += 1
            self._bar(d["done"], d["todo"])
        elif event == "done" and not self.quiet and self.tty and getattr(self, "total", 0):
            print(file=sys.stderr)

    def _bar(self, done: int, total: int) -> None:
        if self.quiet or not total:
            return
        elapsed = time.monotonic() - self.start
        eta = elapsed / done * (total - done) if done else 0
        stats = f"killed {self.counts['killed']} · survived {self.counts['survived']} · {seconds(elapsed)}"
        if done < total:
            stats += f" · ETA {seconds(eta)}"
        if self.tty:
            n = 24
            fill = int(n * done / total)
            bar = self.st("█" * fill, "green") + self.st("░" * (n - fill), "dim")
            sys.stderr.write(f"\r  {bar} {done}/{total}  {stats}\033[K")
            sys.stderr.flush()
        else:
            pct = int(100 * done / total) // 10
            now = time.monotonic()
            if pct != self._last_pct or now - self._last_print > 15:
                self._last_pct, self._last_print = pct, now
                self._line(f"  {done}/{total} mutants  {stats}")


def _config(args, overrides=None):
    from .config import Config

    return Config.load(Path(args.root), overrides or {})


def cmd_run(args) -> int:
    from .config import ConfigError
    from .core import AnalysisError, Interrupted, analyze, save_report
    from .report import render
    from .runner import RunnerError

    overrides = {
        "tests": args.tests or None,
        "source": args.source,
        "exclude": args.exclude,
        "operators": [o.strip() for o in args.operators.split(",") if o.strip()] if args.operators else None,
        "plugins": args.plugins,
        "python": args.python,
        "pytest_args": shlex.split(args.pytest_args) if args.pytest_args else None,
        "jobs": args.jobs,
        "optimize": args.optimize,
        "keep_coverage": args.keep_coverage,
        "max_mutants": args.max_mutants,
        "seed": args.seed,
        "timeout_factor": args.timeout_factor,
        "fail_under": args.fail_under,
        "since": args.since,
        "keep": args.keep,
        "isolate": args.isolate,
        "verify": args.verify,
        "baseline_runs": args.baseline_runs,
    }
    interrupted = False
    try:
        config = _config(args, overrides)
        report = analyze(config, progress=ProgressPrinter(args.quiet))
    except Interrupted as exc:
        report, interrupted = exc.report, True
        print("\ninterrupted: saving a partial report", file=sys.stderr)
    except (ConfigError, AnalysisError, RunnerError, ValueError) as exc:
        return _error(str(exc))

    path = save_report(report, config)
    print(render(report, "console", color=use_color(), limit=0 if args.all else 15))
    st = Style(use_color())
    print(st(f"  Full report: {os.path.relpath(path)}  ·  analysed in {seconds(report.summary.elapsed)}", "dim"))
    print()
    if args.markdown:
        Path(args.markdown).write_text(render(report, "markdown"), encoding="utf-8")
    if args.json:
        Path(args.json).write_text(report.to_json(), encoding="utf-8")
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as fh:
            fh.write(render(report, "markdown") + "\n")
    if interrupted:
        return EXIT_INTERRUPTED
    if config.fail_under is not None and report.summary.mutation_score < config.fail_under:
        print(st(f"  mutation score {report.summary.mutation_score:.1f}% is below --fail-under {config.fail_under}%", "red"),
              file=sys.stderr)
        return EXIT_FAIL_UNDER
    return EXIT_OK


def _load_report(args):
    from .model import Report

    path = Path(args.root) / ".test-reducer" / "report.json"
    try:
        from .config import Config

        path = Config.load(Path(args.root)).report_path
    except Exception:
        pass
    if not path.exists():
        raise FileNotFoundError(f"{path} not found; run `test-reducer` first")
    return Report.load(str(path))


def cmd_report(args) -> int:
    from .report import render

    try:
        report = _load_report(args)
        fmt = {"md": "markdown", "text": "console"}.get(args.format, args.format)
        text = render(report, fmt, color=use_color() and not args.output, limit=0 if args.all else 15 if fmt == "console" else 50)
    except (FileNotFoundError, ValueError) as exc:
        return _error(str(exc))
    if args.output:
        Path(args.output).write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    else:
        print(text)
    return EXIT_OK


def cmd_prune(args) -> int:
    from .prune import plan_prune

    try:
        report = _load_report(args)
    except FileNotFoundError as exc:
        return _error(str(exc))
    if report.partial:
        return _error("the last analysis was interrupted, so its verdicts are incomplete; "
                      "run `test-reducer` to completion before pruning")
    st = Style(use_color())
    plan = plan_prune(report)
    root = Path(report.root)
    if not args.quiet:
        for change in plan.changes:
            for line in change.diff(root).splitlines():
                color = "green" if line.startswith("+") else "red" if line.startswith("-") else "cyan" if line.startswith("@@") else None
                print(st(line, color) if color else line)
    print()
    for nodeid, why in plan.skipped:
        print(st(f"  skipped {nodeid}: {why}", "yellow"))
    for w in plan.warnings:
        print(st(f"  ! {w}", "yellow"))
    files = len(plan.changes)
    deleted = sum(1 for c in plan.changes if c.delete_file)
    summary = f"{plural(plan.removed_count, 'redundant test')} in {plural(files, 'file')}"
    if plan.cases_count != plan.removed_count:
        summary = (f"{plural(plan.removed_count, 'redundant test function')} ({plan.cases_count} test cases) "
                   f"in {plural(files, 'file')}")
    if deleted:
        summary += f" ({deleted} file{'s' if deleted != 1 else ''} left empty → deleted)"
    if not plan.changes:
        print(st("  Nothing to prune.", "green"))
        return EXIT_OK
    if args.write and not args.force:
        from ._git import dirty_files

        dirty = dirty_files(root)
        touched = {c.path.resolve() for c in plan.changes}
        unsafe = sorted(str(p.relative_to(root)) for p in (dirty or []) if p.resolve() in touched)
        if unsafe:
            return _error("these test files have uncommitted changes; commit or stash them first so the "
                          "prune is easy to review and undo (or pass --force): " + ", ".join(unsafe))
    if args.write:
        plan.apply()
        print(st(f"  ✂  Removed {summary}.", "magenta", "bold"))
        print(st("     Tip: run your linter to drop now-unused imports (e.g. `ruff check --fix`),", "dim"))
        print(st("     then `test-reducer` again to confirm the mutation score is unchanged.", "dim"))
        print(st("     Undo: git checkout -- <files>", "dim"))
    else:
        print(st(f"  Would remove {summary}. ", "bold") + st("Run `test-reducer prune --write` to apply.", "dim"))
    return EXIT_OK


def cmd_operators(args) -> int:
    from .mutation import OPERATORS

    st = Style(use_color())
    for name, cls in OPERATORS.items():
        flag = "" if cls.default else st("  (opt-in)", "dim")
        print(f"  {st(name, 'cyan'):<{24 if not st.enabled else 33}} {cls.description}{flag}")
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
