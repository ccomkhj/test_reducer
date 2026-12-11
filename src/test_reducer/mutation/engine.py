"""Find mutation points in a source file and produce mutant source code.

Design notes (see reports/ for the research behind them):

* **Line-preserving text mutants.** A mutant is the original file with one
  span replaced, padded so every other line keeps its number. The orchestrator
  writes it to disk; test processes only compile it. Workers never need to
  import this package, so code imported early (plugins, conftest) is mutated
  correctly, and line numbers in tracebacks and coverage stay meaningful.
  Every text mutant is checked to parse into exactly the intended AST.
* **Scopes for hot-patching.** Each mutant records the outermost function (or
  lambda) containing it. A warm fork-server can then swap that function's
  ``__code__`` instead of re-importing the module. Mutants evaluated at import
  time (module/class bodies, default arguments) have no scope.
* **Noise control.** Logging/print/warnings calls are skipped ("arid" code, as
  in Google's mutation testing), and mutants that compile to the same bytecode
  as the original (equivalent) or as an earlier mutant (duplicate) are flagged:
  a cheap form of Trivial Compiler Equivalence (Papadakis et al., ICSE 2015).
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass, field
from types import CodeType
from typing import Dict, Iterator, List, Optional, Sequence, Set, Tuple

from .operators import Operator, get_operators

PRAGMA = re.compile(r"#.*pragma:\s*no\s+mutate", re.IGNORECASE)
SKIP_FIELDS = {"annotation", "returns", "type_comment", "type_params", "decorator_list"}
#: Receivers whose method calls are logging ("arid"): logger.info(...), log.debug(...)
LOG_NAMES = {"log", "logger", "logging", "_log", "_logger", "LOG", "LOGGER", "structlog"}
ARID_CALLS = {"print", "warnings.warn", "breakpoint"}
FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)

#: (function name, first line) identifying the code object a mutant lives in
Scope = Tuple[str, int]


@dataclass
class MutationPoint:
    index: int
    operator: str
    description: str
    line: int
    col: int
    end_line: int
    end_col: int
    #: Source lines that must execute for the mutant to be reached.
    lines: Tuple[int, ...]
    original: str
    replacement: str
    #: Outermost function containing the mutant; None if it runs at import time.
    scope: Optional[Scope] = None
    #: Set by :meth:`SourceModule.classify`: "equivalent", "duplicate" or "".
    redundancy: str = ""
    # --- private ------------------------------------------------------------
    _parent: ast.AST = field(repr=False, compare=False, default=None)
    _field: str = field(repr=False, compare=False, default="")
    _slot: Optional[int] = field(repr=False, compare=False, default=None)
    _node: ast.AST = field(repr=False, compare=False, default=None)
    _new: ast.AST = field(repr=False, compare=False, default=None)
    _span_node: ast.AST = field(repr=False, compare=False, default=None)
    _span_new: ast.AST = field(repr=False, compare=False, default=None)
    _top: int = field(repr=False, compare=False, default=0)


def _is_docstring(stmt: ast.AST) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _is_skipped_block(node: ast.AST) -> bool:
    """``if __name__ == "__main__":`` and ``if TYPE_CHECKING:`` blocks."""
    if not isinstance(node, ast.If):
        return False
    test = node.test
    if isinstance(test, (ast.Name, ast.Attribute)):
        name = test.id if isinstance(test, ast.Name) else test.attr
        return name == "TYPE_CHECKING"
    if isinstance(test, ast.Compare) and isinstance(test.left, ast.Name):
        return test.left.id == "__name__"
    return False


def _is_dunder_assign(node: ast.AST) -> bool:
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        return any(
            isinstance(t, ast.Name) and t.id.startswith("__") and t.id.endswith("__")
            for t in targets
        )
    return False


def _dotted(node: ast.AST) -> str:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    elif isinstance(node, ast.Call):  # logging.getLogger(__name__).info(...)
        parts.append(_dotted(node.func) + "()")
    return ".".join(reversed(parts))


def is_arid_call(node: ast.AST) -> bool:
    """Calls whose behaviour tests rarely (and needn't) pin down: logging, print, warnings."""
    if not isinstance(node, ast.Call):
        return False
    name = _dotted(node.func)
    if name in ARID_CALLS:
        return True
    receivers = name.split(".")[:-1]
    return any(r in LOG_NAMES or r.startswith(("logging.getLogger", "getLogger")) for r in receivers)


def _segment(source: str, node: ast.AST) -> str:
    try:
        text = ast.get_source_segment(source, node) or ""
    except Exception:  # pragma: no cover - defensive
        text = ""
    return text or _unparse(node)


def _unparse(node: ast.AST) -> str:
    if isinstance(node, ast.Pass):
        return "pass"
    try:
        return ast.unparse(node)
    except Exception:  # pragma: no cover - defensive
        return type(node).__name__


def _scope_of(node: ast.AST) -> Scope:
    name = getattr(node, "name", "<lambda>")
    first = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
    return (name, first)


def code_fingerprint(code: CodeType):
    """Bytecode identity ignoring positions (so padding/parentheses don't matter)."""
    consts = tuple(code_fingerprint(c) if isinstance(c, CodeType) else (type(c).__name__, repr(c))
                   for c in code.co_consts)
    return (code.co_code, consts, code.co_names, code.co_varnames, code.co_freevars,
            code.co_cellvars, code.co_flags, code.co_argcount, code.co_kwonlyargcount)


class SourceModule:
    """A parsed source file and every mutant that can be derived from it."""

    def __init__(
        self,
        path: str,
        source: Optional[str] = None,
        operators: Optional[Sequence[Operator]] = None,
    ):
        self.path = path
        if source is None:
            with open(path, "r", encoding="utf-8") as fh:
                source = fh.read()
        self.source = source
        self._bytes = source.encode("utf-8")
        self._line_offsets = [0]
        for line in self._bytes.splitlines(keepends=True):
            self._line_offsets.append(self._line_offsets[-1] + len(line))
        self.tree = ast.parse(source, filename=path)
        self.operators = list(operators) if operators is not None else get_operators()
        self.pragma_lines: Set[int] = {
            i for i, text in enumerate(source.splitlines(), start=1) if PRAGMA.search(text)
        }
        self.points: List[MutationPoint] = list(self._find())

    # -- discovery -----------------------------------------------------------
    def _find(self) -> Iterator[MutationPoint]:
        by_type: Dict[type, List[Operator]] = {}
        for op in self.operators:
            for t in op.node_types:
                by_type.setdefault(t, []).append(op)
        index = 0
        for parent, fname, slot, node, stmt, scope, top in self._walk(self.tree, None, "", None, None, None, 0):
            for op in by_type.get(type(node), ()):
                for new, description in op.mutate(node):
                    if getattr(new, "lineno", None) is None:
                        ast.copy_location(new, node)
                    ast.fix_missing_locations(new)
                    span_old, span_new = node, new
                    if isinstance(node, (ast.If, ast.While, ast.IfExp)) and hasattr(new, "test"):
                        span_old, span_new = node.test, new.test
                    lines = set(range(span_old.lineno, (span_old.end_lineno or span_old.lineno) + 1))
                    # A mutated statement is its own statement: its parent's line (e.g. the
                    # `def`, which runs at import) says nothing about whether it is reached.
                    owner = node if isinstance(node, ast.stmt) else stmt
                    if owner is not None and not isinstance(owner, (ast.If, ast.While)):
                        lines.add(owner.lineno)
                    yield MutationPoint(
                        index=index,
                        operator=op.name,
                        description=description,
                        line=span_old.lineno,
                        col=span_old.col_offset,
                        end_line=span_old.end_lineno or span_old.lineno,
                        end_col=span_old.end_col_offset or 0,
                        lines=tuple(sorted(lines)),
                        original=_segment(self.source, span_old),
                        replacement=_unparse(span_new),
                        scope=scope,
                        _parent=parent,
                        _field=fname,
                        _slot=slot,
                        _node=node,
                        _new=new,
                        _span_node=span_old,
                        _span_new=span_new,
                        _top=top,
                    )
                    index += 1

    def _walk(self, node, parent, fname, slot, stmt, scope, top):
        if _is_skipped_block(node) or _is_dunder_assign(node):
            return
        if is_arid_call(node) or (isinstance(node, ast.Expr) and is_arid_call(node.value)):
            return
        if isinstance(node, ast.JoinedStr) and sys.version_info < (3, 12):
            return  # f-string sub-expression positions are unreliable before PEP 701
        lineno = getattr(node, "lineno", None)
        if lineno in self.pragma_lines:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return  # pragma on a def/class line skips the whole body
        elif not (isinstance(parent, ast.JoinedStr) and isinstance(node, ast.Constant)):
            if not (isinstance(parent, ast.Expr) and isinstance(node, ast.Constant)):
                if parent is not None:
                    yield parent, fname, slot, node, stmt, scope, top
        if isinstance(node, ast.stmt):
            stmt = node
        for child_field, value in ast.iter_fields(node):
            if child_field in SKIP_FIELDS:
                continue
            child_scope = scope
            if scope is None and isinstance(node, FUNCTION_NODES) and child_field == "body":
                child_scope = _scope_of(node)  # defaults (`args`) still run at definition time
            if isinstance(value, list):
                for i, child in enumerate(value):
                    if not isinstance(child, ast.AST):
                        continue
                    if i == 0 and child_field == "body" and _is_docstring(child) and isinstance(
                        node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                    ):
                        continue
                    child_top = i if isinstance(node, ast.Module) else top
                    yield from self._walk(child, node, child_field, i, stmt, child_scope, child_top)
            elif isinstance(value, ast.AST):
                yield from self._walk(value, node, child_field, None, stmt, child_scope, top)

    # -- mutants -------------------------------------------------------------
    def _offset(self, line: int, col: int) -> int:
        return self._line_offsets[line - 1] + col

    def mutant_source(self, index: int) -> str:
        """The file with mutation ``index`` applied; all line numbers preserved."""
        p = self.points[index]
        old, new = p._span_node, p._span_new
        start = self._offset(old.lineno, old.col_offset)
        end = self._offset(old.end_lineno, old.end_col_offset)
        extra = (old.end_lineno or old.lineno) - old.lineno
        text = _unparse(new)
        if isinstance(new, ast.expr):
            text = "(" + text + "\n" * extra + ")"  # newlines are free inside brackets
        else:
            text = text + " \\\n" * extra  # keep the logical line, keep numbering
        return (self._bytes[:start] + text.encode("utf-8") + self._bytes[end:]).decode("utf-8")

    def _splice(self, point: MutationPoint, new: ast.AST) -> None:
        if point._slot is None:
            setattr(point._parent, point._field, new)
        else:
            getattr(point._parent, point._field)[point._slot] = new

    def _expected_dump(self, point: MutationPoint) -> str:
        """AST dump of the mutated top-level statement (the only part that may differ)."""
        self._splice(point, point._new)
        try:
            return ast.dump(self.tree.body[point._top])
        finally:
            self._splice(point, point._node)

    def _top_span(self, top: int) -> Tuple[int, int]:
        stmt = self.tree.body[top]
        first = min([stmt.lineno] + [d.lineno for d in getattr(stmt, "decorator_list", [])])
        return first, stmt.end_lineno or stmt.lineno

    def _compile_top(self, text: str, top: int) -> CodeType:
        """Compile only the top-level statement containing a mutant (lines kept in place)."""
        first, last = self._top_span(top)
        lines = text.splitlines(keepends=True)[first - 1:last]
        return compile("\n" * (first - 1) + "".join(lines), self.path, "exec", dont_inherit=True)

    def _compile_ast_top(self, point: MutationPoint) -> CodeType:
        self._splice(point, point._new)
        try:
            module = ast.Module(body=[self.tree.body[point._top]], type_ignores=[])
            return compile(module, self.path, "exec", dont_inherit=True)
        finally:
            self._splice(point, point._node)

    def check(self, index: int) -> Optional[str]:
        """Return the validated mutant source, or None if it can't be produced faithfully."""
        result = self._checked(self.points[index])
        return result[0] if result else None

    def _checked(self, point: MutationPoint):
        """(source, fingerprint) of a mutant whose text matches the intended AST change."""
        try:
            text = self.mutant_source(point.index)
            fp = code_fingerprint(self._compile_top(text, point._top))
        except (SyntaxError, ValueError, UnicodeDecodeError):
            return None
        try:
            if fp == code_fingerprint(self._compile_ast_top(point)):
                return text, fp
        except (SyntaxError, ValueError):
            return None
        # Bytecode can differ only through line-number NOPs (multi-line spans): compare ASTs.
        try:
            body = ast.parse(text).body
        except SyntaxError:
            return None
        self._splice(point, point._new)
        try:
            same = len(body) == len(self.tree.body) and ast.dump(body[point._top]) == ast.dump(self.tree.body[point._top])
        finally:
            self._splice(point, point._node)
        return (text, fp) if same else None

    def classify(self, points: Optional[Sequence[MutationPoint]] = None) -> None:
        """Flag invalid, equivalent and duplicate mutants by comparing compiled bytecode."""
        originals: Dict[int, object] = {}
        seen: Set[Tuple[int, object]] = set()
        for p in (self.points if points is None else points):
            checked = self._checked(p)
            if checked is None:
                p.redundancy = "invalid"
                continue
            if p._top not in originals:
                originals[p._top] = code_fingerprint(self._compile_top(self.source, p._top))
            fp = checked[1]
            if fp == originals[p._top]:
                p.redundancy = "equivalent"
            elif (p._top, fp) in seen:
                p.redundancy = "duplicate"
            else:
                seen.add((p._top, fp))
