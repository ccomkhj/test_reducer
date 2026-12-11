"""Runner interface.

A runner knows how to execute a test suite (1) as-is, recording per-test
outcome, duration and line coverage, and (2) against a single mutant,
reporting which tests failed. ``PytestRunner`` is the only implementation
today; a ``unittest`` or fork-server runner can be added behind this interface.
"""

from __future__ import annotations


class RunnerError(RuntimeError):
    """The test runner could not be started or used."""


class Runner:
    name = ""

    def probe(self) -> None:  # pragma: no cover - interface
        """Validate the environment before any expensive work."""

    def run(self, select=None, paths=None, targets=None, mutant=None, timeout=None):  # pragma: no cover
        raise NotImplementedError

    def run_mutant(self, file, index, tests, test_paths, timeout):  # pragma: no cover
        raise NotImplementedError

    def cleanup(self, force: bool = False) -> None:  # pragma: no cover - interface
        pass
