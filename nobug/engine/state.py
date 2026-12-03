"""Plain data passed from the engine to the UI at each pause.

These dataclasses are the whole engine-to-UI interface. They carry already
rendered values (see :class:`ValueRepr`), computed while the engine still holds
the live objects, so the UI never touches a raw debuggee object. That also lets
an out-of-process frontend serialize these structures unchanged later on.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# Rendering limits. Keep captures bounded so a huge or cyclic object can't
# stall the debugger or blow up the UI.
MAX_STR = 150
MAX_ITEMS = 50
MAX_DEPTH = 2


def short_repr(value: object, limit: int = MAX_STR) -> str:
    """A safe, length-bounded ``repr`` that never raises, with strings in
    double quotes (also inside builtin containers)."""
    try:
        text = _repr(value, limit, set())
    except Exception as exc:  # a debuggee's __repr__ may be broken
        return f"<unreprable: {exc.__class__.__name__}>"
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def double_quoted(s: str) -> str:
    """``repr(s)``, but always in double quotes."""
    return '"' + "".join('\\"' if c == '"' else "'" if c == "'" else repr(c)[1:-1] for c in s) + '"'


_BRACKETS = {list: ("[", "]"), tuple: ("(", ")"), set: ("{", "}"), frozenset: ("frozenset({", "})"), dict: ("{", "}")}


def _repr(value: object, limit: int, seen: set[int]) -> str:
    # Exact types only: a subclass may define its own __repr__.
    kind = type(value)
    if kind is str:
        return double_quoted(value[:limit])
    if kind not in _BRACKETS or not value:
        return repr(value)
    open_, close = _BRACKETS[kind]
    if id(value) in seen:
        return open_ + "..." + close  # a cycle, as Python's repr shows it
    seen.add(id(value))
    parts: list[str] = []
    size = 0
    for item in value.items() if kind is dict else value:
        parts.append(f"{_repr(item[0], limit, seen)}: {_repr(item[1], limit, seen)}" if kind is dict
                     else _repr(item, limit, seen))
        size += len(parts[-1]) + 2
        if size > limit:  # the caller truncates anyway; stop building
            break
    seen.discard(id(value))
    trailing = "," if kind is tuple and len(value) == 1 else ""
    return open_ + ", ".join(parts) + trailing + close


@dataclass
class ValueRepr:
    """A depth-limited, eager rendering of a Python value."""

    type_name: str
    text: str
    children: list[tuple[str, "ValueRepr"]] | None = None


def _container_items(value: object) -> list[tuple[str, object]] | None:
    """The (label, child) pairs to recurse into, or None if *value* is a leaf."""
    if isinstance(value, dict):
        return [(short_repr(k, 40), v) for k, v in list(value.items())[:MAX_ITEMS]]
    if isinstance(value, (list, tuple)) and not isinstance(value, (str, bytes, bytearray)):
        return [(str(i), v) for i, v in enumerate(list(value)[:MAX_ITEMS])]
    if isinstance(value, (set, frozenset)):
        return [("•", v) for v in list(value)[:MAX_ITEMS]]
    return None


def describe(value: object, depth: int = 0, _seen: frozenset | None = None) -> ValueRepr:
    """Render *value* into a :class:`ValueRepr`, one container level at a time.

    Locals, watches, and on-demand evaluation all render through here, so a
    value looks the same wherever it shows up.
    """
    if _seen is None:
        _seen = frozenset()
    vr = ValueRepr(type_name=type(value).__name__, text=short_repr(value))
    if depth >= MAX_DEPTH:
        return vr

    vid = id(value)
    children: list[tuple[str, ValueRepr]] | None = None
    try:
        items = _container_items(value)
        if items is not None:
            if vid in _seen:
                return vr  # cycle: stop at the leaf repr
            seen = _seen | {vid}
            children = [(label, describe(v, depth + 1, seen)) for label, v in items]
    except Exception:
        children = None  # iteration over a hostile object: degrade to the leaf repr

    if children:
        vr.children = children
    return vr


@dataclass
class FrameSnapshot:
    """One frame in the call stack at a pause, with its own locals.

    Per-frame locals let the UI walk the stack with ``u``/``d`` and show each
    frame's variables, the way pdb does. Only the innermost frame's are filled
    in at the pause; the rest are ``None`` until the UI asks for them, since an
    outer module frame can hold thousands of globals.
    """

    func: str
    file: str
    line: int
    locals: list[tuple[str, "ValueRepr"]] | None = None
    changed: set[str] = field(default_factory=set)
    inline: InlineView | None = None  # set while stepping through this frame's expressions


@dataclass
class ExprStep:
    """One resolved sub-expression on the current line (the Thonny-style view).

    ``col``/``end_col`` are character offsets into the source line, so the UI
    can underline the exact span being explained.
    """

    text: str
    value_text: str
    type_name: str
    col: int
    end_col: int
    # A recorded value the live prediction can't produce (a call, comprehension,
    # f-string, ...). Used to decide when the post-run collapse is worth showing.
    opaque: bool = False


@dataclass
class InlineView:
    """A frame's expression stepping (``e``/``E``), like Thonny's expression box,
    drawn over the line being evaluated.

    *text* is the source line with each piece evaluated so far replaced by its
    value. *highlight* is the focused piece in *text*: ``"before"`` it runs, or
    ``"after"``, when it has just become a value. *done* are the other values
    already substituted. *steps* lists every evaluation so far, in order.
    """

    line: int
    text: str
    highlight: tuple[int, int] | None
    kind: str | None
    done: list[tuple[int, int]]
    focus_text: str
    steps: list[ExprStep]


@dataclass
class WatchValue:
    """A pinned expression and its current value (or the error evaluating it)."""

    expr: str
    value: ValueRepr | None = None
    error: str | None = None
    changed: bool = False


@dataclass
class PauseState:
    """Everything the UI needs to render a single pause."""

    event: str = "line"               # "line" | "exception" (post-mortem) | "finished"
    file: str = ""
    line: int = 0
    func: str = ""
    line_text: str = ""
    stack: list[FrameSnapshot] = field(default_factory=list)
    watches: list[WatchValue] = field(default_factory=list)
    expr_steps: list[ExprStep] = field(default_factory=list)
    # The predicted "⇒ target = value" final step for an assignment line, if any.
    line_result: ExprStep | None = None
    # The line a step-over just executed, resolved with real values (incl. call
    # results). Set only when that line contained a call, empty otherwise.
    ran_line_text: str = ""
    ran_steps: list[ExprStep] = field(default_factory=list)
    message: str = ""                 # "finished" status, or the "exception" traceback
