"""Expression stepping via AST instrumentation, modelled on Thonny's tracer.

Every loaded sub-expression ``N`` is rewritten as::

    __nobug_record__(__nobug_before__(id), N)

so the program itself reports each piece of a line as it runs: ``before`` fires
just before ``N`` is evaluated, the recorder just after, with its value. Pieces
not worth listing after a step over (literals, containers) report through
``__nobug_after__`` instead, which, like ``__nobug_before__``, is a C builtin
that passes its argument straight through until expression stepping starts
(see :func:`set_stepping`), so the extra calls cost little the rest of the time. Passing
the value straight through keeps evaluation order, ``and``/``or``
short-circuiting and exceptions intact: a fragment that never runs never reports.

The recorder serves two purposes:

* it keeps the latest value of each node per frame, so a stepped-over line can
  be shown collapsed to its real values, call results included
  (:meth:`Recorder.steps_for_line`);
* while the user steps through expressions (``e``/``E``), it forwards each
  event to the tracer, which decides whether to pause there (see
  ``Tracer.expr_event``).

Following Thonny, nodes carry a few facts the stepping rules need: whether a
node is the function part of a call (which gets no stops of its own), whether
its value is shown by its statement instead (an assignment's right-hand side),
and which parent becomes "about to run" once it's evaluated (the last argument
of a call, the right operand of ``+``, a short-circuiting ``or`` operand).

Left alone, because wrapping would change meaning or fail to compile:
assignment targets, annotations (evaluated lazily and introspected as text),
docstrings, slices, the insides of f-strings, lambda bodies, comprehension
bodies (only the first ``for``'s iterable runs in the enclosing scope), and
``match`` patterns.
"""

from __future__ import annotations

import ast
import inspect
from dataclasses import dataclass
from sys import _getframe
from types import FrameType

from ..state import ExprStep, short_repr

RECORDER_NAME = "__nobug_record__"
BEFORE_NAME = "__nobug_before__"
AFTER_NAME = "__nobug_after__"

# Stand-ins while not stepping: int(node_id) is node_id, and an empty dict's
# get(node_id, value) is value.
_IDLE_BEFORE = int
_IDLE_AFTER = {}.get

# (lineno, col, end_lineno, end_col), with character (not byte) columns.
Span = tuple[int, int, int, int]

# The node types listed in the "last evaluated" view of a stepped-over line.
_SUMMARY_TYPES = (
    ast.Name,
    ast.Attribute,
    ast.Subscript,
    ast.BinOp,
    ast.UnaryOp,
    ast.BoolOp,
    ast.Compare,
    ast.IfExp,
    ast.Call,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
    ast.JoinedStr,
)

# Values the line-by-line preview (cheap.resolve_line) can't show. A recorded
# value for one of these is new information after a step over.
_OPAQUE_TYPES = (
    ast.Call,
    ast.IfExp,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
    ast.JoinedStr,
)

_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_OPAQUE_INSIDE = (ast.JoinedStr, ast.Lambda, *(getattr(ast, n) for n in ("TemplateStr",) if hasattr(ast, n)))
# Statements whose last child doesn't lead back to a "statement about to finish"
# stop, as in Thonny: the value is already on show, or the body follows.
_NO_STMT_AGAIN = (ast.Expr, ast.While, ast.For, ast.AsyncFor, ast.If, ast.Try, ast.With, ast.AsyncWith)


@dataclass(slots=True)
class NodeInfo:
    span: Span
    text: str                 # source text if on one line, else ""
    is_stmt: bool = False
    summary: bool = False     # listed in the "last evaluated" view
    opaque: bool = False
    stops: bool = True        # False for a call's function part
    skip_after: bool = False  # value shown by the parent statement instead
    literal: bool = False     # a string literal: shown as written, not re-quoted
    # (parent node id, "last" | "or" | "and"): once this node is evaluated (and,
    # for or/and, short-circuits), the parent is about to run its own step.
    again: tuple[int, str] | None = None


def _char_col(line: str, byte_col: int) -> int:
    return len(line.encode("utf-8")[:byte_col].decode("utf-8", errors="replace"))


def _last_child(node: ast.AST) -> ast.AST | None:
    """Thonny's ``get_last_child``: the child evaluated last, after which the
    parent itself runs (a call is made, an operator applied, a value stored)."""
    match node:
        case ast.Call():
            kw = [k.value for k in node.keywords]
            return (kw or node.args or [node.func])[-1]
        case ast.BoolOp() | ast.Tuple() | ast.List() | ast.Set():
            items = node.values if isinstance(node, ast.BoolOp) else node.elts
            return items[-1] if items else None
        case ast.BinOp():
            return node.right
        case ast.Compare():
            return node.comparators[-1]
        case ast.UnaryOp():
            return node.operand
        case ast.Dict():
            return node.values[-1] if node.values else None
        case ast.Return() | ast.Assign() | ast.AugAssign() | ast.Yield() | ast.YieldFrom():
            return node.value
        case ast.Assert():
            return node.msg or node.test
        case ast.Raise():
            return node.cause or node.exc
        case ast.Subscript():
            sl = node.slice
            if isinstance(sl, ast.Slice):
                return sl.step or sl.upper or sl.lower or node.value
            return sl
    return None


class _Instrumentor(ast.NodeTransformer):
    def __init__(self, source_lines: list[str]) -> None:
        self._lines = source_lines
        self.nodes: list[NodeInfo] = []
        self.stmt_at_line: dict[int, int] = {}
        self._again: dict[int, tuple[int, str]] = {}  # id(ast node) -> (parent, kind)
        self._call_funcs: set[int] = set()
        self._skip_after: set[int] = set()
        self._docstrings: set[int] = set()

    # -- bookkeeping -----------------------------------------------------
    def _span(self, node: ast.AST) -> Span | None:
        lineno, end_lineno = getattr(node, "lineno", None), getattr(node, "end_lineno", None)
        col, end = getattr(node, "col_offset", None), getattr(node, "end_col_offset", None)
        if None in (lineno, end_lineno, col, end) or not (1 <= lineno <= end_lineno <= len(self._lines)):
            return None
        return (lineno, _char_col(self._lines[lineno - 1], col),
                end_lineno, _char_col(self._lines[end_lineno - 1], end))

    def _register(self, node: ast.AST, span: Span, **info) -> int:
        ln, col, end_ln, end = span
        text = self._lines[ln - 1][col:end] if ln == end_ln else ""
        self.nodes.append(NodeInfo(span, text, **info))
        node_id = len(self.nodes) - 1
        child = _last_child(node)
        if isinstance(child, ast.Starred):
            child = child.value
        if child is not None and not isinstance(node, _NO_STMT_AGAIN):
            self._again[id(child)] = (node_id, "last")
        if isinstance(node, ast.BoolOp):
            kind = "or" if isinstance(node.op, ast.Or) else "and"
            for value in node.values[:-1]:
                self._again[id(value)] = (node_id, kind)
        if isinstance(node, ast.Call):
            self._call_funcs.add(id(node.func))
        if isinstance(node, ast.Assign):
            self._skip_after.add(id(node.value))
        return node_id

    def _mark_docstring(self, body: list[ast.stmt]) -> None:
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            self._docstrings.add(id(body[0]))

    # -- dispatch --------------------------------------------------------
    def visit(self, node: ast.AST) -> ast.AST:
        if id(node) in self._docstrings:
            return node
        if isinstance(node, ast.stmt):
            span = self._span(node)
            if span is not None:
                node_id = self._register(node, span, is_stmt=True)
                self.stmt_at_line.setdefault(span[0], node_id)
            return super().visit(node)
        if isinstance(node, ast.expr):
            return self._visit_expr(node)
        return super().visit(node)

    def _visit_expr(self, node: ast.expr) -> ast.AST:
        ctx = getattr(node, "ctx", None)
        unwrappable = (
            isinstance(node, (ast.Starred, ast.Slice))
            or (ctx is not None and not isinstance(ctx, ast.Load))
            or (isinstance(node, ast.Tuple) and any(isinstance(e, ast.Slice) for e in node.elts))
        )
        span = None if unwrappable else self._span(node)
        if span is None:
            self.generic_visit(node)  # a store target still loads its parts (a[i] = ...)
            return node

        node_id = self._register(
            node, span,
            summary=isinstance(node, _SUMMARY_TYPES),
            opaque=isinstance(node, _OPAQUE_TYPES),
            stops=id(node) not in self._call_funcs,
            skip_after=id(node) in self._skip_after,
            again=self._again.get(id(node)),
            literal=isinstance(node, ast.Constant) and isinstance(node.value, str),
        )
        if isinstance(node, _COMPREHENSIONS):
            node.generators[0].iter = self.visit(node.generators[0].iter)
        elif not isinstance(node, _OPAQUE_INSIDE):
            self.generic_visit(node)

        before = ast.Call(func=ast.Name(id=BEFORE_NAME, ctx=ast.Load()), args=[ast.Constant(node_id)], keywords=[])
        after = RECORDER_NAME if self.nodes[node_id].summary else AFTER_NAME
        call = ast.Call(func=ast.Name(id=after, ctx=ast.Load()), args=[before, node], keywords=[])
        ast.copy_location(call, node)
        ast.fix_missing_locations(call)
        return call

    # -- annotations are left alone --------------------------------------
    # They're evaluated lazily (PEP 649) and introspected as source text by
    # annotationlib, dataclasses and inspect, which would see the wrapper.
    def visit_arg(self, node: ast.arg) -> ast.AST:
        return node

    def _visit_def(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.AST:
        self._mark_docstring(node.body)
        node.decorator_list = [self.visit(d) for d in node.decorator_list]
        node.args = self.visit(node.args)
        node.body = [self.visit(stmt) for stmt in node.body]
        return node

    visit_FunctionDef = _visit_def
    visit_AsyncFunctionDef = _visit_def

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        self._mark_docstring(node.body)
        node.decorator_list = [self.visit(d) for d in node.decorator_list]
        node.bases = [self.visit(b) for b in node.bases]
        node.keywords = [self.visit(k) for k in node.keywords]
        node.body = [self.visit(stmt) for stmt in node.body]
        return node

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST:
        node.target = self.visit(node.target)
        if node.value is not None:
            node.value = self.visit(node.value)
        return node

    def visit_TypeAlias(self, node: ast.TypeAlias) -> ast.AST:
        return node

    def visit_match_case(self, node: ast.match_case) -> ast.AST:
        # A Call is not a valid pattern; instrument only the guard and body.
        if node.guard is not None:
            node.guard = self.visit(node.guard)
        node.body = [self.visit(stmt) for stmt in node.body]
        return node


class Recorder:
    """Per-module receiver of the instrumentation's calls.

    Injected into the module's globals as :data:`RECORDER_NAME` (the value
    hook) and, via :attr:`before`, :data:`BEFORE_NAME`. Values are kept per
    frame, so recursive calls don't overwrite each other's; a frame's values
    are released when it returns (see :meth:`frame_returned`), except the most
    recent one's, which the next pause may still want to show.

    ``hook`` is the tracer: while expression stepping is active it gets every
    event. Otherwise each call costs one attribute check.
    """

    def __init__(self, nodes: list[NodeInfo], stmt_at_line: dict[int, int], hook=None) -> None:
        self.nodes = nodes
        self.stmt_at_line = stmt_at_line
        self.hook = hook
        self._values: dict[FrameType, dict[int, object]] = {}
        self._last_returned: tuple[FrameType, dict[int, object]] | None = None

    def before(self, node_id: int) -> int:
        hook = self.hook
        if hook is not None and hook.expr_active:
            hook.expr_event(_getframe(1), self, node_id, False, None)
        return node_id

    def after(self, node_id: int, value: object) -> object:
        """The value of a piece that isn't recorded, only stepped through."""
        hook = self.hook
        if hook is not None and hook.expr_active:
            hook.expr_event(_getframe(1), self, node_id, True, value)
        return value

    def __call__(self, node_id: int, value: object) -> object:
        frame = _getframe(1)
        try:
            self._values[frame][node_id] = value
        except KeyError:
            last = self._last_returned
            if last is not None and last[0] is frame:  # a generator resuming after a yield
                self._last_returned = None
                values = last[1]
            else:
                values = {}
            values[node_id] = value
            self._values[frame] = values
        hook = self.hook
        if hook is not None and hook.expr_active:
            hook.expr_event(frame, self, node_id, True, value)
        return value

    def frame_returned(self, frame: FrameType) -> None:
        values = self._values.pop(frame, None)
        if values is not None:
            self._last_returned = (frame, values)

    def _values_for(self, frame: FrameType) -> dict[int, object]:
        if frame in self._values:
            return self._values[frame]
        if self._last_returned is not None and self._last_returned[0] is frame:
            return self._last_returned[1]
        return {}

    def steps_for_line(self, lineno: int, frame: FrameType) -> list[ExprStep]:
        """ExprSteps for every span on *lineno* recorded in *frame*, innermost first."""
        recorded = self._values_for(frame)
        out: list[ExprStep] = []
        seen: set[tuple[int, int]] = set()
        for node_id, value in recorded.items():
            info = self.nodes[node_id]
            ln, col, end_ln, end = info.span
            if ln != lineno or end_ln != lineno or not info.summary or (col, end) in seen:
                continue
            if callable(value) or inspect.ismodule(value):
                continue  # functions/classes/modules are noise
            seen.add((col, end))
            out.append(ExprStep(
                text=info.text,
                value_text=short_repr(value),
                type_name=type(value).__name__,
                col=col,
                end_col=end,
                opaque=info.opaque,
            ))
        out.sort(key=lambda s: (s.end_col - s.col, s.col))
        return out


def instrument_source(source: str, filename: str, hook=None) -> tuple[object, Recorder]:
    """Parse, instrument, and compile *source*.

    Returns ``(code_object, recorder)``; the recorder must be injected into the
    execution globals (see :func:`recorder_globals`) before the code runs.
    Raises on malformed input, like ``ast.parse``/``compile`` do, so callers
    should catch and fall back to the original source.
    """
    tree = ast.parse(source, filename=filename, mode="exec")
    transformer = _Instrumentor(source.splitlines())
    transformer._mark_docstring(tree.body)
    new_tree = transformer.visit(tree)
    ast.fix_missing_locations(new_tree)
    code = compile(new_tree, filename, "exec", dont_inherit=True)
    return code, Recorder(transformer.nodes, transformer.stmt_at_line, hook)


def recorder_globals(recorder: Recorder) -> dict[str, object]:
    """The names an instrumented module needs in its globals."""
    stepping = recorder.hook is not None and recorder.hook.expr_active
    return {RECORDER_NAME: recorder, **_markers(recorder, stepping)}


def _markers(recorder: Recorder, stepping: bool) -> dict[str, object]:
    if stepping:
        return {BEFORE_NAME: recorder.before, AFTER_NAME: recorder.after}
    return {BEFORE_NAME: _IDLE_BEFORE, AFTER_NAME: _IDLE_AFTER}


def set_stepping(stepping: bool) -> None:
    """Switch every instrumented module's markers on or off."""
    import sys

    for module in list(sys.modules.values()):
        namespace = getattr(module, "__dict__", None)
        recorder = namespace.get(RECORDER_NAME) if isinstance(namespace, dict) else None
        if isinstance(recorder, Recorder):
            namespace.update(_markers(recorder, stepping))
