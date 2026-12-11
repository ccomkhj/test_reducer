"""Run pytest for the baseline and for every mutant.

Two execution modes share one retry/timeout loop:

* **fork server** (default on POSIX): one long-lived pytest process per worker
  collects the suite once; for each mutant it forks, hot-swaps the mutated
  function's ``__code__`` (or installs an import hook if the module isn't
  loaded yet) and runs every covering test. No interpreter start-up or
  collection per mutant. This is the warm-session design of mutmut 3.
* **isolated subprocess** (``--isolate``, Windows, and mutants that run at import
  time such as module constants or default arguments): a fresh
  ``python -m pytest`` that imports the mutant source through an import hook.

Mutants never touch files on disk; the orchestrator writes mutant source to a
temp dir and workers compile it with the original filename.
"""

from __future__ import annotations

import json
import os
import select as _select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set

from .base import Runner, RunnerError

PACKAGE_DIR = Path(__file__).resolve().parent.parent
EXIT_INVALID_MUTANT = 97
WORKER_ENV = ("TEST_REDUCER_OUT", "TEST_REDUCER_TARGETS", "TEST_REDUCER_SELECT", "TEST_REDUCER_MUTANT",
              "TEST_REDUCER_SERVER", "TEST_REDUCER_CMD_FD", "TEST_REDUCER_REPLY_FD", "TEST_REDUCER_SERVER_FILES")


@dataclass
class RunResult:
    """Events from one pytest run (subprocess or forked child)."""

    #: nodeid -> {"outcome", "duration", "path", "lines", "keep"}
    results: Dict[str, dict] = field(default_factory=dict)
    started: List[str] = field(default_factory=list)
    collect_errors: List[dict] = field(default_factory=list)
    global_lines: Dict[str, List[int]] = field(default_factory=dict)
    returncode: Optional[int] = None
    timed_out: bool = False
    invalid: bool = False
    #: fork server only: how the mutant was applied (patched/import-hook/unpatchable)
    applied: str = ""
    crashed: str = ""
    wall: float = 0.0
    output: str = ""


@dataclass
class MutantJob:
    file: str  # absolute path of the mutated source file
    source: str  # path of the mutant source text
    scope: Optional[Sequence] = None  # (function name, first line) or None
    tests: Sequence[str] = ()


@dataclass
class MutantOutcome:
    killers: List[str]
    timed_out: List[str]
    status_detail: str = ""
    #: tests that could not even run: import/collection broke, or pytest crashed
    crashed: List[str] = field(default_factory=list)
    error: bool = False
    invalid: bool = False
    #: "fork" or "isolated"
    mode: str = ""


class ServerDied(RuntimeError):
    pass


class PytestRunner(Runner):
    name = "pytest"

    def __init__(
        self,
        root: Path,
        python: str,
        pytest_args: Sequence[str] = (),
        test_paths: Sequence[str] = (),
        isolate: bool = False,
        source_files: Sequence[str] = (),
    ):
        self.root = Path(root)
        self.python = python
        self.pytest_args = list(pytest_args)
        self.test_paths = list(test_paths)
        self.source_files = [os.path.realpath(f) for f in source_files]
        self.use_fork = not isolate and hasattr(os, "fork") and os.name == "posix"
        self.workdir = Path(tempfile.mkdtemp(prefix="test-reducer-"))
        self._extra_args: List[str] = []
        self._env = self._build_env()
        self._local = threading.local()
        self._servers: List["ForkServer"] = []
        self._procs: Set[subprocess.Popen] = set()
        self._lock = threading.Lock()

    # -- setup ---------------------------------------------------------------
    def _build_env(self) -> Dict[str, str]:
        # Make `test_reducer` importable in the target interpreter even when the
        # tool lives in another environment (pipx/uvx): expose just our package.
        shim = self.workdir / "shim"
        shim.mkdir()
        link = shim / "test_reducer"
        try:
            os.symlink(PACKAGE_DIR, link, target_is_directory=True)
        except OSError:  # pragma: no cover - e.g. Windows without symlink rights
            shutil.copytree(PACKAGE_DIR, link)
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(p for p in (str(shim), env.get("PYTHONPATH", "")) if p)
        for key in WORKER_ENV:
            env.pop(key, None)
        return env

    def probe(self) -> None:
        """Check the interpreter and adapt to installed pytest plugins."""
        code = (
            "import importlib.util as u, json, sys;"
            "print(json.dumps({'version': list(sys.version_info[:2]),"
            " 'pytest': bool(u.find_spec('pytest')),"
            " 'xdist': bool(u.find_spec('xdist')),"
            " 'cov': bool(u.find_spec('pytest_cov'))}))"
        )
        try:
            out = subprocess.run(
                [self.python, "-c", code], cwd=self.root, env=self._env,
                capture_output=True, text=True, timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RunnerError(f"could not start Python interpreter {self.python!r}: {exc}")
        if out.returncode != 0:
            raise RunnerError(f"interpreter {self.python!r} failed:\n{out.stderr.strip()}")
        info = json.loads(out.stdout.strip().splitlines()[-1])
        if tuple(info["version"]) < (3, 9):
            raise RunnerError(f"{self.python} is Python {info['version']}; 3.9+ is required")
        if not info["pytest"]:
            raise RunnerError(
                f"pytest is not installed for {self.python}. Install it there "
                "(e.g. `pip install pytest`) or point --python at your project's venv."
            )
        if info["xdist"]:
            self._extra_args += ["-n", "0"]  # parallelism is ours; keep each run serial
        if info["cov"]:
            self._extra_args += ["--no-cov"]

    def _cmd(self, quiet: bool, paths: Optional[Sequence[str]] = None) -> List[str]:
        style = ["--tb=no", "-q"] if quiet else ["--tb=short"]
        return [
            self.python, "-m", "pytest", "-p", "test_reducer.runner.worker", "-p", "no:cacheprovider",
            *style, *self.pytest_args, *self._extra_args,
            *(paths if paths is not None else self.test_paths),
        ]

    # -- one subprocess ------------------------------------------------------
    def run(
        self,
        select: Optional[Sequence[str]] = None,
        paths: Optional[Sequence[str]] = None,
        targets: Optional[Sequence[str]] = None,
        mutant: Optional[dict] = None,
        timeout: Optional[float] = None,
    ) -> RunResult:
        fd, out_path = tempfile.mkstemp(suffix=".jsonl", dir=self.workdir)
        os.close(fd)
        env = dict(self._env)
        env["TEST_REDUCER_OUT"] = out_path
        tmp_files = [out_path]
        if targets is not None:
            tpath = out_path + ".targets.json"
            Path(tpath).write_text(json.dumps(list(targets)), encoding="utf-8")
            env["TEST_REDUCER_TARGETS"] = tpath
            tmp_files.append(tpath)
        if select is not None:
            spath = out_path + ".select"
            Path(spath).write_text("\n".join(select) + "\n", encoding="utf-8")
            env["TEST_REDUCER_SELECT"] = spath
            tmp_files.append(spath)
        if mutant is not None:
            env["TEST_REDUCER_MUTANT"] = json.dumps(mutant)
        log_path = out_path + ".log"
        tmp_files.append(log_path)
        result = RunResult()
        start = time.monotonic()
        with open(log_path, "w", encoding="utf-8", errors="replace") as log:
            proc = subprocess.Popen(
                self._cmd(quiet=mutant is not None, paths=paths), cwd=self.root, env=env,
                stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                start_new_session=(os.name != "nt"),
            )
            with self._lock:
                self._procs.add(proc)
            try:
                result.returncode = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                result.timed_out = True
                _kill(proc)
            finally:
                with self._lock:
                    self._procs.discard(proc)
        result.wall = time.monotonic() - start
        result.output = Path(log_path).read_text(encoding="utf-8", errors="replace")[-6000:]
        result.invalid = result.returncode == EXIT_INVALID_MUTANT
        parse_events(out_path, result)
        for f in tmp_files:
            _unlink(f)
        return result

    # -- mutants -------------------------------------------------------------
    def _server(self) -> "ForkServer":
        server = getattr(self._local, "server", None)
        if server is None or not server.alive():
            server = ForkServer(self)
            with self._lock:
                self._servers.append(server)
            self._local.server = server
        return server

    def run_mutant(self, job: MutantJob, test_paths: Dict[str, str], timeout: float) -> MutantOutcome:
        """Run every test in ``job.tests`` against the mutant; return all killers."""
        mutant = {"file": job.file, "source": job.source, "scope": list(job.scope) if job.scope else None}

        def isolated(pending: Sequence[str]) -> RunResult:
            paths = sorted({test_paths[t] for t in pending})
            return self.run(select=pending, paths=paths, mutant=mutant, timeout=timeout)

        if self.use_fork:
            def forked(pending: Sequence[str]) -> RunResult:
                return self._server().execute(mutant, pending, timeout)

            try:
                first = forked(job.tests)
                if first.applied in ("patched", "import-hook") or first.invalid:
                    out = _until_complete(forked, job.tests, test_paths, self.root, first)
                    out.mode = "fork"
                    return out
            except ServerDied:
                pass  # fall through to an isolated run
        out = _until_complete(isolated, job.tests, test_paths, self.root)
        out.mode = "isolated"
        return out

    def cleanup(self, force: bool = False) -> None:
        """Stop every process; ``force`` kills busy fork servers instead of letting them finish."""
        with self._lock:
            procs = list(self._procs)
        for proc in procs:  # still running only if the analysis was interrupted
            _kill(proc)
        for server in self._servers:
            server.close(wait=0 if force else 5)
        shutil.rmtree(self.workdir, ignore_errors=True)


class ForkServer:
    """A pytest session that has collected everything and forks per job."""

    def __init__(self, runner: PytestRunner, start_timeout: float = 600.0):
        self.runner = runner
        cmd_r, self._cmd_w = os.pipe()
        self._reply_r, reply_w = os.pipe()
        env = dict(runner._env)
        env.update({
            "TEST_REDUCER_SERVER": "1",
            "TEST_REDUCER_CMD_FD": str(cmd_r),
            "TEST_REDUCER_REPLY_FD": str(reply_w),
            "TEST_REDUCER_SERVER_FILES": json.dumps(runner.source_files),
        })
        fd, self.log_path = tempfile.mkstemp(suffix=".server.log", dir=runner.workdir)
        os.close(fd)
        self._log = open(self.log_path, "w", encoding="utf-8", errors="replace")
        self.proc = subprocess.Popen(
            runner._cmd(quiet=True), cwd=runner.root, env=env, stdout=self._log, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, pass_fds=(cmd_r, reply_w), start_new_session=True,
        )
        os.close(cmd_r)
        os.close(reply_w)
        self._commands = os.fdopen(self._cmd_w, "w", encoding="utf-8")
        self._replies = os.fdopen(self._reply_r, "r", encoding="utf-8")
        hello = self._read(start_timeout)
        if not hello.get("ready"):
            raise ServerDied("fork server did not start")

    def alive(self) -> bool:
        return self.proc.poll() is None

    def _read(self, timeout: float) -> dict:
        ready, _, _ = _select.select([self._replies], [], [], timeout)
        line = self._replies.readline() if ready else ""
        if not line:
            self.close()
            raise ServerDied(Path(self.log_path).read_text(encoding="utf-8", errors="replace")[-2000:])
        return json.loads(line)

    def execute(self, mutant: dict, select: Sequence[str], timeout: float) -> RunResult:
        fd, out_path = tempfile.mkstemp(suffix=".jsonl", dir=self.runner.workdir)
        os.close(fd)
        job = dict(mutant, out=out_path, select=list(select), timeout=timeout)
        start = time.monotonic()
        try:
            self._commands.write(json.dumps(job) + "\n")
            self._commands.flush()
        except (BrokenPipeError, OSError) as exc:
            self.close()
            raise ServerDied(str(exc))
        reply = self._read(timeout + 60)
        result = RunResult(timed_out=reply.get("timed_out", False), wall=time.monotonic() - start)
        parse_events(out_path, result)
        _unlink(out_path)
        return result

    def close(self, wait: float = 5) -> None:
        for fh in (getattr(self, "_commands", None), getattr(self, "_replies", None)):
            try:
                if fh:
                    fh.close()
            except OSError:
                pass
        if self.proc.poll() is None:
            try:
                self.proc.wait(timeout=wait)
            except subprocess.TimeoutExpired:
                _kill(self.proc)
        self._log.close()


def _until_complete(execute: Callable[[Sequence[str]], RunResult], tests: Sequence[str],
                    test_paths: Dict[str, str], root: Path, first: Optional[RunResult] = None) -> MutantOutcome:
    """Run until every test has a verdict.

    A test that hangs is blamed for the timeout (a kill) and the rest re-run;
    tests that cannot even import/collect are recorded as ``crashed``.
    """
    pending = list(tests)
    killers: List[str] = []
    timed_out: List[str] = []
    crashed: List[str] = []
    detail = ""
    rounds = 0
    while pending:
        res = first if (rounds == 0 and first is not None) else execute(pending)
        rounds += 1
        if res.invalid:
            return MutantOutcome([], [], "mutant does not compile", invalid=True)
        wanted = set(pending)
        done = set()
        for nodeid, data in res.results.items():
            if nodeid in wanted:
                done.add(nodeid)
                if data["outcome"] == "failed":
                    killers.append(nodeid)
        if res.collect_errors:
            errored = _errored_tests(pending, done, res.collect_errors, test_paths)
            crashed.extend(errored)
            done.update(errored)
            detail = detail or "breaks import/collection"
        if res.timed_out:
            hung = [t for t in res.started if t in wanted and t not in done]
            if hung:
                timed_out.append(hung[-1])
                done.add(hung[-1])
            elif not done:
                crashed.extend(pending)  # hung at import time, before any test started
                detail = "import hangs"
                break
        elif not done:
            if rounds > 1:
                break  # leftovers that never run (e.g. filtered by user options)
            if res.crashed or res.returncode not in (0, 5, None):
                crashed.extend(pending)  # e.g. conftest import failed, or the child died
                detail = detail or (res.crashed or f"pytest exited with code {res.returncode}")
                break
            return MutantOutcome(killers, timed_out, "selected tests were not collected", error=True)
        # Re-run whatever did not get a verdict (after a hang, or `-x` in addopts).
        pending = [t for t in pending if t not in done]
    return MutantOutcome(sorted(set(killers)), timed_out, detail, crashed=sorted(set(crashed)))


def _kill(proc: subprocess.Popen) -> None:
    try:
        if os.name != "nt":
            os.killpg(proc.pid, signal.SIGKILL)
        else:  # pragma: no cover
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover
        pass


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def parse_events(path: str, result: RunResult) -> None:
    try:
        fh = open(path, "r", encoding="utf-8")
    except OSError:
        return
    with fh:
        for raw in fh:
            try:
                ev = json.loads(raw)
            except ValueError:
                continue  # partially written line from a killed process
            kind = ev.get("event")
            if kind == "start":
                result.started.append(ev["nodeid"])
            elif kind == "result":
                result.results[ev["nodeid"]] = ev
            elif kind == "collect_error":
                result.collect_errors.append(ev)
            elif kind == "global_lines":
                result.global_lines = ev["lines"]
            elif kind == "invalid":
                result.invalid = True
            elif kind == "applied":
                result.applied = ev["how"]
                result.invalid = result.invalid or ev["how"] == "invalid"
            elif kind == "crash":
                result.crashed = ev.get("error", "crashed")


def _errored_tests(pending, done, errors, test_paths) -> List[str]:
    """Tests that could not run because their module failed to collect."""
    bad_files = set()
    for err in errors:
        path = err.get("path")
        if not path:  # session-level error (e.g. a conftest at the root)
            return [t for t in pending if t not in done]
        bad_files.add(os.path.realpath(path))
    out = []
    for t in pending:
        if t in done:
            continue
        p = os.path.realpath(test_paths[t])
        if p in bad_files or any(p.startswith(b + os.sep) for b in bad_files):
            out.append(t)
    return out


def default_python(root: Path) -> str:
    """Pick the interpreter that most likely has the project's dependencies."""
    venv = os.environ.get("VIRTUAL_ENV")
    candidates = []
    if venv:
        candidates.append(Path(venv))
    candidates += [root / ".venv", root / "venv"]
    for base in candidates:
        for rel in ("bin/python", "Scripts/python.exe"):
            exe = base / rel
            if exe.exists():
                return str(exe)
    return sys.executable
