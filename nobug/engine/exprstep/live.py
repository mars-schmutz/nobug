"""Per-frame state of expression stepping, and how it's drawn.

Mirrors Thonny's ``_save_current_state``: each event updates which statement
and which "root" expression the frame is working through, the evaluations made
so far, and the current focus. :func:`render` turns that into an
:class:`~nobug.engine.state.InlineView` for the UI.

Events: ``"statement"`` (a statement is about to run), ``"before"`` (an
expression is about to be evaluated), ``"after"`` (it was, with a value) and
``"again"`` (its last part is done, so the expression or statement itself runs
next: a call is made, a value stored).
"""

from __future__ import annotations

import re

from ..state import MAX_STR, ExprStep, InlineView, short_repr
from .instrument import NodeInfo, Recorder, Span

INLINE_REPR = 60

# A backslash-escaped quote whose backslash isn't itself escaped.
_ESCAPED_QUOTE = re.compile(r"(?<!\\)(?:\\\\)*\\['\"]")


def _contains(outer: Span, inner: Span) -> bool:
    return (outer[0], outer[1]) <= (inner[0], inner[1]) and (inner[2], inner[3]) <= (outer[2], outer[3])


class ExprView:
    __slots__ = ("recorder", "root", "evaluations", "focus", "event")

    def __init__(self, recorder: Recorder, statement: int | None) -> None:
        self.recorder = recorder
        self.root: int | None = None
        self.evaluations: list[tuple[int, object]] = []
        self.focus = statement
        self.event = "statement"

    @property
    def focus_span(self) -> Span | None:
        return None if self.focus is None else self.recorder.nodes[self.focus].span

    def at_statement(self) -> bool:
        return self.event == "statement" or (self.event == "again" and self.recorder.nodes[self.focus].is_stmt)

    def update(self, event: str, node_id: int, value: object, frame_changed: bool) -> None:
        node = self.recorder.nodes[node_id]
        if not node.is_stmt:
            if event == "before" and (
                frame_changed
                or self.root is None
                or self.at_statement()
                or not _contains(self.recorder.nodes[self.root].span, node.span)
            ):
                self.root = node_id
                self.evaluations = []
            elif self.root is None:
                self.root = node_id  # joined mid-expression (e.g. a call returning)
            if event == "after":
                self.evaluations.append((node_id, value))
        self.focus = node_id
        self.event = event


def _shown(node: NodeInfo, value: object, limit: int = MAX_STR) -> str:
    if not (node.literal and node.text):
        return short_repr(value, limit)
    # Like Thonny, an escaped quote is shown the way repr() writes the string,
    # which switches to the other quote instead of escaping. Not for raw
    # strings, where the backslash is part of the value.
    prefix = node.text[: len(node.text) - len(node.text.lstrip("rRuU"))]
    return repr(value) if "r" not in prefix.lower() and _ESCAPED_QUOTE.search(node.text) else node.text


def render(view: ExprView, lines: list[str]) -> InlineView | None:
    """Draw *view* on its focus line, or None when there's nothing to draw
    (the frame is at the start of a statement)."""
    if view.root is None or view.focus is None:
        return None
    nodes = view.recorder.nodes
    focus = nodes[view.focus]
    line = focus.span[0]
    if not 1 <= line <= len(lines):
        return None
    source = lines[line - 1].rstrip("\n")

    values = [(nodes[i], _shown(nodes[i], v, INLINE_REPR)) for i, v in view.evaluations]
    # A later evaluation that contains an earlier one replaced it (once "a * b"
    # is a value, a and b are gone). Only pieces on this one line can be drawn.
    visible = []
    for i, (node, text) in enumerate(values):
        ln, col, end_ln, end = node.span
        if ln != line or end_ln != line:
            continue
        if any(_contains(later.span, node.span) for later, _ in values[i + 1:]):
            continue
        visible.append((col, end, text))
    visible.sort()

    out: list[str] = []
    placed: list[tuple[int, int, int, int]] = []  # (col, end, new_start, new_end)
    pos = 0
    for col, end, text in visible:
        out.append(source[pos:col])
        start = sum(map(len, out))
        out.append(text)
        placed.append((col, end, start, start + len(text)))
        pos = end
    out.append(source[pos:])

    def shift(c: int) -> int:
        return c + sum((ne - ns) - (e - s) for s, e, ns, ne in placed if e <= c)

    ln, col, end_ln, end = focus.span
    end = end if end_ln == line else len(source)
    if view.event == "after":
        own = next((p for p in placed if p[:2] == (col, end)), None)
        highlight, kind = (own[2], own[3]) if own else None, "after"
    else:
        own = None
        highlight, kind = (shift(col), shift(end)), "before"
    done = [(ns, ne) for s, e, ns, ne in placed if (s, e, ns, ne) != own]

    steps = [
        ExprStep(text=node.text or "…", value_text=_shown(node, v), type_name=type(v).__name__,
                 col=node.span[1], end_col=node.span[3])
        for node, v in ((nodes[i], v) for i, v in view.evaluations)
    ]
    return InlineView(line, "".join(out), highlight, kind, done, focus.text, steps)
