"""Plain data structures shared by every stage of the pipeline.

Everything here round-trips through JSON (``.test-reducer/report.json``), which
is the contract between ``test-reducer run`` and the follow-up commands
(``report``, ``prune``, ``pytest --reduced``) and anything you build on top.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

#: 2: mutant ids are ``file#index``; import-breaking mutants get their own status;
#:    killers and crashed are disjoint; ``partial`` and ``import_time`` added.
SCHEMA_VERSION = 2

# Mutant statuses
KILLED = "killed"
SURVIVED = "survived"
NO_COVERAGE = "no_coverage"
TIMEOUT = "timeout"  # counted as killed (by the test that hung)
ERROR = "error"  # infrastructure problem; excluded from the score
#: the mutant makes the module fail to import: says nothing about any test; excluded from the score
BREAKS_IMPORT = "breaks_import"
#: the run was interrupted before this mutant ran; excluded from the score
NOT_RUN = "not_run"

# Test statuses after reduction
KEPT = "kept"
REDUNDANT = "redundant"
FAILING = "failing"  # failed or was skipped without mutation; never touched
FLAKY = "flaky"  # outcome changed between baseline runs; never touched


def short_nodeid(nodeid: str, relative_to: str) -> str:
    """``tests/a.py::test_x`` -> ``test_x`` when ``relative_to`` is in tests/a.py too."""
    file, sep, rest = nodeid.partition("::")
    return rest if sep and file == relative_to.partition("::")[0] else nodeid


@dataclass
class TestResult:
    __test__ = False  # not a pytest test class

    nodeid: str
    file: str
    outcome: str  # passed | failed | skipped
    duration: float = 0.0
    #: Covered source lines: {"pkg/mod.py": [3, 4, 9]}
    lines: Dict[str, List[int]] = field(default_factory=dict)
    kills: List[str] = field(default_factory=list)
    status: str = ""
    #: Marked ``@pytest.mark.keep`` or matched a ``keep`` pattern: never removed.
    pinned: bool = False
    #: Only tests changed since ``--since REF`` are candidates for removal.
    candidate: bool = True
    #: Why a test was kept or removed, e.g. "only test killing 3 mutants".
    reason: str = ""
    #: For redundant tests: kept tests that together catch everything this one does.
    covered_by: List[str] = field(default_factory=list)
    duplicate_of: Optional[str] = None

    @property
    def passed(self) -> bool:
        return self.outcome == "passed"


@dataclass
class Mutant:
    id: str
    file: str
    index: int
    line: int
    col: int
    operator: str
    description: str
    original: str
    replacement: str
    lines: List[int] = field(default_factory=list)
    status: str = ""
    #: tests that fail (or hang) with this mutant; never contains a crashed test
    killers: List[str] = field(default_factory=list)
    #: tests that could not even import/collect with this mutant: no credit to them
    crashed: List[str] = field(default_factory=list)
    covered_by: List[str] = field(default_factory=list)
    detail: str = ""
    #: module-level code, reached by every test only because importing runs it
    import_time: bool = False

    @property
    def detected(self) -> bool:
        return self.status in (KILLED, TIMEOUT)


@dataclass
class Summary:
    tests_total: int = 0
    tests_passing: int = 0
    tests_kept: int = 0
    tests_redundant: int = 0
    mutants_total: int = 0
    mutants_killed: int = 0
    mutants_survived: int = 0
    mutants_no_coverage: int = 0
    mutants_timeout: int = 0
    mutants_error: int = 0
    mutants_breaks_import: int = 0
    mutants_not_run: int = 0
    #: equivalent/duplicate/invalid mutants skipped before running (bytecode-identical)
    mutants_filtered: int = 0
    #: mutants re-run against the reduced suite to confirm it still kills them
    mutants_verified: int = 0
    #: kill-matrix cells that did not reproduce on re-run (dropped as unreliable)
    unstable_cells: int = 0
    duration_full: float = 0.0
    duration_kept: float = 0.0
    elapsed: float = 0.0

    @property
    def mutation_score(self) -> float:
        scored = self.mutants_killed + self.mutants_timeout + self.mutants_survived + self.mutants_no_coverage
        if not scored:
            return 0.0
        return 100.0 * (self.mutants_killed + self.mutants_timeout) / scored

    @property
    def reduction(self) -> float:
        if not self.tests_passing:
            return 0.0
        return 100.0 * self.tests_redundant / self.tests_passing


@dataclass
class Report:
    root: str
    sources: List[str]
    tests: Dict[str, TestResult]
    mutants: List[Mutant]
    summary: Summary
    #: Groups of tests that kill exactly the same mutants and cover the same lines.
    duplicates: List[List[str]] = field(default_factory=list)
    settings: Dict[str, Any] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)
    #: content hashes of sources, test files and conftests, to detect staleness
    fingerprints: Dict[str, str] = field(default_factory=dict)
    version: int = SCHEMA_VERSION
    tool_version: str = ""
    created: str = ""
    #: the run was interrupted: verdicts rest on an incomplete matrix; prune and --reduced refuse it
    partial: bool = False

    # -- convenience ---------------------------------------------------------
    @property
    def kept(self) -> List[TestResult]:
        return [t for t in self.tests.values() if t.status == KEPT]

    @property
    def redundant(self) -> List[TestResult]:
        return [t for t in self.tests.values() if t.status == REDUNDANT]

    @property
    def survived(self) -> List[Mutant]:
        return [m for m in self.mutants if m.status == SURVIVED]

    # -- (de)serialisation ---------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["summary"]["mutation_score"] = round(self.summary.mutation_score, 2)
        data["summary"]["reduction"] = round(self.summary.reduction, 2)
        return data

    def to_json(self, indent: Optional[int] = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Report":
        summary_fields = {k: v for k, v in data["summary"].items() if k in Summary.__dataclass_fields__}
        return cls(
            root=data["root"],
            sources=data["sources"],
            tests={k: TestResult(**v) for k, v in data["tests"].items()},
            mutants=[Mutant(**m) for m in data["mutants"]],
            summary=Summary(**summary_fields),
            duplicates=data.get("duplicates", []),
            settings=data.get("settings", {}),
            warnings=data.get("warnings", []),
            fingerprints=data.get("fingerprints", {}),
            version=data.get("version", SCHEMA_VERSION),
            tool_version=data.get("tool_version", ""),
            created=data.get("created", ""),
            partial=data.get("partial", False),
        )

    @classmethod
    def load(cls, path: str) -> "Report":
        with open(path, "r", encoding="utf-8") as fh:
            return cls.from_dict(json.load(fh))

    def save(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(self.to_json())
            fh.write("\n")
