"""A prompt for a coding agent: close the gaps without bloating the suite.

``test-reducer report -f agent | claude`` (or paste it into any agent).
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List

from ..model import NO_COVERAGE, SURVIVED, Mutant, Report
from . import register
from .console import redundant_sorted


def _context(root: Path, m: Mutant, cache: Dict[str, List[str]], radius: int = 2) -> str:
    if m.file not in cache:
        try:
            cache[m.file] = (root / m.file).read_text(encoding="utf-8").splitlines()
        except OSError:
            cache[m.file] = []
    lines = cache[m.file]
    if not lines:
        return ""
    lo, hi = max(1, m.line - radius), min(len(lines), m.line + radius)
    width = len(str(hi))
    return "\n".join(
        f"{'>' if n == m.line else ' '} {n:>{width}} | {lines[n - 1]}" for n in range(lo, hi + 1)
    )


@register("agent")
def render_agent(report: Report, limit: int = 30, **options) -> str:
    root = Path(report.root)
    survived = sorted((m for m in report.mutants if m.status in (SURVIVED, NO_COVERAGE)),
                      key=lambda m: (m.file, m.line))
    redundant = redundant_sorted(report)
    out: List[str] = []
    add = out.append
    add("# Task: make the test suite smaller and stronger")
    add("")
    add("This is a mutation-testing report from test-reducer. A *mutant* is a small, deliberate bug "
        "injected into the source code; a good test suite fails when a mutant is present.")
    add("")
    add("Rules:")
    add("- Write the **fewest** tests that make each listed mutant fail. One well-chosen test (or a new "
        "`pytest.mark.parametrize` case on an existing test) can often kill several mutants.")
    add("- Assert on exact values and edge cases (boundaries, empty inputs, error messages), not just "
        "types or truthiness.")
    add("- Do not add tests for behaviour that is already checked. Do not change the source code. If a "
        "mutant cannot change observable behaviour (an *equivalent mutant*), say so and skip it.")
    add("- When finished, run `test-reducer` again; the mutation score must go up and no new test may be "
        "reported as redundant.")
    add("")
    if survived:
        by_line: Dict[tuple, List[Mutant]] = {}
        for m in survived:
            by_line.setdefault((m.file, m.line), []).append(m)
        add(f"## Undetected mutants ({len(survived)} on {len(by_line)} lines)")
        add("")
        cache: Dict[str, List[str]] = {}
        for i, ((file, line), group) in enumerate(list(by_line.items())[: limit or None], start=1):
            reached = max(len(m.covered_by) for m in group)
            if any(m.import_time for m in group):
                where = " (module-level: runs when the module is imported; check whether any code path reads it)"
            elif reached:
                where = f" (executed by {reached} tests)"
            else:
                where = " (never executed by any test)"
            add(f"### {i}. `{file}:{line}`{where}")
            add("")
            ctx = _context(root, group[0], cache)
            if ctx:
                add("```")
                add(ctx)
                add("```")
                add("")
            add("None of these changes makes a test fail:")
            add("")
            for m in group:
                add(f"- `{' '.join(m.original.split())}` → `{' '.join(m.replacement.split())}` ({m.operator})")
            add("")
        if limit and len(by_line) > limit:
            add(f"({len(by_line) - limit} more lines in `.test-reducer/report.json`.)")
            add("")
    if redundant:
        add(f"## Redundant tests ({len(redundant)})")
        add("")
        add("These tests catch nothing the rest of the suite does not already catch. Delete them "
            "(`test-reducer prune --write`) or merge them into the tests named below. Tests flagged "
            "with weak assertions may be worth fixing instead of deleting.")
        add("")
        for t in redundant[: limit or None]:
            add(f"- `{t.nodeid}`: {t.reason}")
        if limit and len(redundant) > limit:
            add(f"- … {len(redundant) - limit} more")
        add("")
    return "\n".join(out)
