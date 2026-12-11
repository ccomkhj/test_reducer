"""Human-friendly terminal report."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Tuple

from .._term import Style, plural, seconds, truncate, width
from ..model import NO_COVERAGE, SURVIVED, Mutant, Report, TestResult, short_nodeid
from . import register


def redundant_sorted(report: Report) -> List[TestResult]:
    """Most actionable first: tests that check nothing, then duplicates, then subsumed."""

    def key(t: TestResult):
        if not t.kills:
            rank = 0
        elif t.duplicate_of:
            rank = 1
        else:
            rank = 2
        return (rank, t.file, t.nodeid)

    return sorted(report.redundant, key=key)


@dataclass
class FileGaps:
    file: str
    detected: int = 0
    survived: int = 0
    no_coverage: int = 0

    @property
    def undetected(self) -> int:
        return self.survived + self.no_coverage

    @property
    def score(self) -> float:
        total = self.detected + self.undetected
        return 100.0 * self.detected / total if total else 0.0


def file_gaps(report: Report) -> List[FileGaps]:
    """Per-file mutant outcomes, files with the most undetected mutants first.

    Only files with at least one undetected mutant are returned; errored mutants are ignored.
    """
    by_file: Dict[str, FileGaps] = {}
    for m in report.mutants:
        g = by_file.setdefault(m.file, FileGaps(m.file))
        if m.detected:
            g.detected += 1
        elif m.status == SURVIVED:
            g.survived += 1
        elif m.status == NO_COVERAGE:
            g.no_coverage += 1
    return sorted((g for g in by_file.values() if g.undetected), key=lambda g: (-g.undetected, g.file))


def survived_sorted(report: Report) -> List[Mutant]:
    """Surviving mutants, worst files (most undetected mutants) first, then by position."""
    rank = {g.file: i for i, g in enumerate(file_gaps(report))}
    return sorted(report.survived, key=lambda m: (rank[m.file], m.line, m.col))


def split_import_time(mutants: List[Mutant]) -> Tuple[List[Mutant], List[Mutant]]:
    """(survivors in code tests call, survivors in module-level code every test merely imports)."""
    return [m for m in mutants if not m.import_time], [m for m in mutants if m.import_time]


#: Heading note for import-time survivors (shared by every renderer).
IMPORT_TIME_NOTE = "module-level values no test checks (reached only because importing runs them)"


def mutant_counts(s) -> List[Tuple[str, int, str]]:
    """(label, count, color) for the summary line; zero counts other than killed are omitted."""
    rows = [("killed", s.mutants_killed + s.mutants_timeout, "green"),
            ("survived", s.mutants_survived, "red"),
            ("not covered", s.mutants_no_coverage, "yellow"),
            ("break import (not scored)", s.mutants_breaks_import, "gray"),
            ("not run", s.mutants_not_run, "gray"),
            ("errors", s.mutants_error, "gray")]
    return [r for i, r in enumerate(rows) if i == 0 or r[1]]


def mutant_label(m: Mutant, limit: int = 60) -> str:
    old = truncate(m.original, limit // 2)
    new = truncate(m.replacement, limit // 2)
    return f"{old}  →  {new}"


@register("console")
def render_console(report: Report, color: bool = False, limit: int = 15, **options) -> str:
    st = Style(color)
    s = report.summary
    w = width()
    out: List[str] = []
    add = out.append

    add("")
    add(st(" test-reducer", "bold") + st(f" {report.tool_version}", "dim"))
    add("")
    if report.partial:
        add("  " + st("PARTIAL REPORT", "yellow", "bold")
            + st("  the run was interrupted; verdicts below are incomplete", "yellow"))
        add("")
    failing = s.tests_total - s.tests_passing
    suite = f"{plural(s.tests_total, 'test')}"
    if failing:
        suite += st(f" ({failing} failing/skipped, ignored)", "yellow")
    add(f"  {st('Suite', 'bold'):<20} {suite} · {seconds(s.duration_full)}")
    parts = [f"{s.mutants_total} mutants"] + [st(f"{n} {label}", c) for label, n, c in mutant_counts(s)]
    add(f"  {st('Mutants', 'bold'):<20} " + " · ".join(parts))
    score_color = "green" if s.mutation_score >= 80 else "yellow" if s.mutation_score >= 60 else "red"
    add(f"  {st('Score', 'bold'):<20} " + st(f"{s.mutation_score:.1f}%", score_color, "bold") + " mutation score")
    add(f"  {st('Scope', 'bold'):<20} " + st(_scope(report), "dim"))
    add("")

    since = report.settings.get("since")
    candidates = [t for t in report.tests.values() if t.candidate and t.passed]
    if report.partial:
        add("  " + st("…  No verdict yet: the run stopped before every mutant ran.", "yellow", "bold"))
    elif s.tests_redundant and since:
        add("  " + st("✂  ", "magenta")
            + st(f"{s.tests_redundant} of {plural(len(candidates), 'test')} changed since {since}", "bold")
            + st(" add nothing", "magenta", "bold")
            + st("   the existing suite already catches every bug they catch", "dim"))
    elif s.tests_redundant:
        guarantees = "same mutation score" + (", same line coverage" if report.settings.get("keep_coverage", True) else "")
        add("  " + st("✂  ", "magenta") + st(f"{s.tests_passing} → {s.tests_kept} tests", "bold")
            + st(f"  (−{s.reduction:.0f}%)", "magenta", "bold") + st(f"   {guarantees}", "dim"))
        if s.duration_full:
            add(st(f"     {seconds(s.duration_full)} → {seconds(s.duration_kept)} test time", "dim"))
    elif since:
        add("  " + st(f"✓  All {plural(len(candidates), 'test')} changed since {since} earn their place.", "green", "bold"))
    else:
        add("  " + st("✓  Every test earns its place — nothing to remove.", "green", "bold"))
    add("")

    kept = sorted(report.kept, key=lambda t: (t.file, t.nodeid))
    if kept:
        add(st(f"  KEPT ({len(kept)})", "bold", "green") + st("  the tests that catch bugs", "dim"))
        _test_list(out, st, kept, limit, "✓", "green", w, lambda t: t.reason)
        if limit and len(kept) > limit:
            add(st(f"    … {len(kept) - limit} more", "dim"))
        add("")

    redundant = redundant_sorted(report)
    if redundant:
        add(st(f"  REDUNDANT ({len(redundant)})", "bold", "magenta") + st("  catch nothing the kept tests miss", "dim"))

        _test_list(out, st, redundant, limit, "✗", "magenta", w, lambda t: t.reason)
        if limit and len(redundant) > limit:
            add(st(f"    … {len(redundant) - limit} more (test-reducer report --all)", "dim"))
        add("")

    gaps = file_gaps(report)
    if len(gaps) > 1:  # one file: the mutant list below says it all
        add(st(f"  GAPS BY FILE ({len(gaps)})", "bold", "yellow") + st("  undetected mutants (survived + not covered)", "dim"))
        file_w = min(50, max(len(g.file) for g in gaps[:limit or None]) + 2)
        for g in gaps[: limit if limit else None]:
            add(f"    {st(truncate(g.file, file_w - 2), 'cyan'):<{file_w + (9 if color else 0)}}"
                f"{g.undetected:>5} undetected" + st(f"  ({g.survived} survived, {g.no_coverage} not covered,"
                                                    f" {g.score:.0f}% score)", "dim"))
        if limit and len(gaps) > limit:
            add(st(f"    … {len(gaps) - limit} more", "dim"))
        add("")

    survived, import_time = split_import_time(survived_sorted(report))
    _mutant_list(out, st, survived, limit, w, "SURVIVING MUTANTS", "bugs no test catches")
    _mutant_list(out, st, import_time, limit, w, "IMPORT-TIME SURVIVORS", IMPORT_TIME_NOTE)

    for warning in report.warnings:
        add(st(f"  ! {warning}", "yellow"))
    if report.warnings:
        add("")

    steps = []
    if report.partial:
        steps.append(("test-reducer", "run to completion (prune and pytest --reduced refuse a partial report)"))
    elif s.tests_redundant:
        steps.append(("pytest --reduced", f"run only the {s.tests_kept} kept tests (full suite stays for nightly)"))
        steps.append(("test-reducer prune", f"preview a diff deleting {plural(s.tests_redundant, 'redundant test')}"))
    if s.mutants_survived:
        steps.append(("test-reducer report -f agent", f"prompt for your coding agent to close {plural(s.mutants_survived, 'gap')}"))
    if steps:
        add(st("  Next", "bold"))
        for cmd, what in steps:
            add(f"    {st(cmd, 'cyan'):<{38 if not color else 47}} {st(what, 'dim')}")
        add("")
    return "\n".join(out)


def _mutant_list(out, st, mutants, limit, w, title, note) -> None:
    if not mutants:
        return
    out.append(st(f"  {title} ({len(mutants)})", "bold", "red") + st(f"  {note}", "dim"))
    loc_w = min(40, max(len(f"{m.file}:{m.line}") for m in mutants) + 2)
    for m in mutants[: limit if limit else None]:
        loc = f"{m.file}:{m.line}"
        pad = " " * max(1, loc_w - len(loc))
        out.append(f"    {st(loc, 'cyan')}{pad}{mutant_label(m, max(30, w - loc_w - 8))}")
    if limit and len(mutants) > limit:
        out.append(st(f"    … {len(mutants) - limit} more", "dim"))
    out.append("")


def _scope(report: Report) -> str:
    """What the verdicts are measured against: they hold for this code, not forever."""
    st = report.settings
    parts = [f"commit {st['commit']}" if st.get("commit") else "working tree"]
    ops = st.get("operators") or []
    if ops:
        parts.append(plural(len(ops), "operator"))
    if st.get("since"):
        parts.append(f"tests changed since {st['since']}")
    s = report.summary
    if s.mutants_verified:
        check = f"verified on {plural(s.mutants_verified, 'mutant')}"
        if s.unstable_cells:
            check += f" ({s.unstable_cells} unstable kills dropped)"
        parts.append(check)
    return " · ".join(parts)


def _test_list(out, st, tests, limit, mark, color, w, describe) -> None:
    """Tests grouped under their file, names without the file prefix.

    Names and reasons both identify and explain a verdict, so neither is cut to fit the other:
    a reason that does not fit beside the name goes on its own line below it.
    """
    shown = tests[: limit or None]
    names = {t.nodeid: short_nodeid(t.nodeid, t.nodeid) for t in shown}
    indent = 8  # "      ✗ "
    name_w = min(56, max(len(n) for n in names.values()) + 2)
    by_file = {}
    for t in shown:
        by_file.setdefault(t.file, []).append(t)
    for file, group in by_file.items():
        out.append(st(f"    {file}", "dim"))
        for t in group:
            reason = " ".join(describe(t).split())
            if len(reason) <= w - indent - name_w:
                out.append(f"      {st(mark, color)} {truncate(names[t.nodeid], name_w - 2):<{name_w}}" + st(reason, "dim"))
            else:
                out.append(f"      {st(mark, color)} {truncate(names[t.nodeid], w - indent)}")
                out.append(" " * (indent + 2) + st(truncate(reason, w - indent - 2), "dim"))
