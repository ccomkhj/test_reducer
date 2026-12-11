"""Markdown report, e.g. for a pull-request comment or a CI job summary."""

from __future__ import annotations

from typing import List

from .._term import seconds
from ..model import Report
from . import register
from .console import IMPORT_TIME_NOTE, file_gaps, mutant_counts, redundant_sorted, split_import_time, survived_sorted


def _code(text: str) -> str:
    text = " ".join(text.split()).replace("|", "\\|")
    if len(text) > 80:
        text = text[:79] + "…"
    return f"`{text}`" if "`" not in text else text


@register("markdown")
def render_markdown(report: Report, limit: int = 50, **options) -> str:
    s = report.summary
    out: List[str] = []
    add = out.append
    add("## ✂️ test-reducer")
    add("")
    if report.partial:
        add("> ⚠️ **Partial report**: the run was interrupted, so these verdicts are incomplete.")
    elif s.tests_redundant:
        add(f"**{s.tests_passing} → {s.tests_kept} tests (−{s.reduction:.0f}%)** with the same "
            f"mutation score{' and line coverage' if report.settings.get('keep_coverage', True) else ''}.")
    else:
        add("**Every test earns its place.** Nothing to remove.")
    add("")
    add("| | Full suite | Reduced suite |")
    add("|---|---:|---:|")
    add(f"| Tests | {s.tests_passing} | {s.tests_kept} |")
    add(f"| Test time | {seconds(s.duration_full)} | {seconds(s.duration_kept)} |")
    add(f"| Mutation score | {s.mutation_score:.1f}% | {s.mutation_score:.1f}% |")
    add("")
    add(f"Mutants: {s.mutants_total} total, " + ", ".join(f"{n} {label}" for label, n, _ in mutant_counts(s)) + ".")
    add("")

    redundant = redundant_sorted(report)
    if redundant:
        add(f"<details><summary><b>Redundant tests ({len(redundant)})</b></summary>")
        add("")
        add("| Test | Why it is redundant |")
        add("|---|---|")
        for t in redundant[: limit or None]:
            add(f"| `{t.nodeid}` | {t.reason} |")
        if limit and len(redundant) > limit:
            add(f"| … | {len(redundant) - limit} more |")
        add("")
        add("</details>")
        add("")

    gaps = file_gaps(report)
    if len(gaps) > 1:  # one file: the mutant list below says it all
        add(f"<details><summary><b>Gaps by file ({len(gaps)})</b>: where undetected mutants are</summary>")
        add("")
        add("| File | Undetected | Survived | Not covered | Score |")
        add("|---|---:|---:|---:|---:|")
        for g in gaps[: limit or None]:
            add(f"| `{g.file}` | {g.undetected} | {g.survived} | {g.no_coverage} | {g.score:.0f}% |")
        if limit and len(gaps) > limit:
            add(f"| … | {len(gaps) - limit} more | | | |")
        add("")
        add("</details>")
        add("")

    survived, import_time = split_import_time(survived_sorted(report))
    _mutant_table(out, survived, limit, "Surviving mutants", "bugs no test catches, worst files first")
    _mutant_table(out, import_time, limit, "Import-time survivors", IMPORT_TIME_NOTE)
    for w in report.warnings:
        add(f"> ⚠️ {w}")
    if report.warnings:
        add("")
    return "\n".join(out)


def _mutant_table(out: List[str], mutants, limit: int, title: str, note: str) -> None:
    if not mutants:
        return
    out.append(f"<details><summary><b>{title} ({len(mutants)})</b>: {note}</summary>")
    out.append("")
    out.append("| Location | Original | Mutant |")
    out.append("|---|---|---|")
    for m in mutants[: limit or None]:
        out.append(f"| `{m.file}:{m.line}` | {_code(m.original)} | {_code(m.replacement)} |")
    if limit and len(mutants) > limit:
        out.append(f"| … | {len(mutants) - limit} more | |")
    out.append("")
    out.append("</details>")
    out.append("")
