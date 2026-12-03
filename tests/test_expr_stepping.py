"""Thonny-style expression stepping: e (F7) and E (F6)."""

import subprocess
import sys

from test_ui import _until, run_ui

EXAMPLE = """\
def my_func(n):
    return n ** 2

def main():
    my_func(2)

main()
"""


def _view(state, frame: int = 0):
    """(text, highlighted text, kind) of a frame's overlay, or the line event."""
    view = state.stack[frame].inline
    if view is None:
        return ("line", state.stack[frame].line)
    s, e = view.highlight
    return (view.text.strip(), view.text[s:e], view.kind)


def _at_line(d, line: int):
    d.session.breakpoints.set(d.path, line)
    state = d.do(d.session.cont)
    d.session.breakpoints.clear(d.path, line)
    assert state.line == line
    return state


def test_e_steps_through_each_piece_and_into_calls(debug):
    d = debug(EXAMPLE)
    d.wait()
    _at_line(d, 5)
    seen = [_view(d.do(d.session.expr_into)) for _ in range(5)]
    assert seen == [
        ("my_func(2)", "my_func(2)", "before"),
        ("my_func(2)", "2", "before"),
        ("my_func(2)", "2", "after"),
        ("my_func(2)", "my_func(2)", "before"),   # arguments done, about to call
        ("line", 2),                              # inside my_func
    ]
    seen = [_view(d.do(d.session.expr_into)) for _ in range(9)]
    assert seen == [
        ("return n ** 2", "n ** 2", "before"),
        ("return n ** 2", "n", "before"),
        ("return 2 ** 2", "2", "after"),
        ("return 2 ** 2", "2", "before"),
        ("return 2 ** 2", "2", "after"),
        ("return 2 ** 2", "2 ** 2", "before"),    # about to apply **
        ("return 4", "4", "after"),
        ("return 4", "return 4", "before"),       # about to return
        ("4", "4", "after"),                      # back in main, the call replaced by its value
    ]


def test_E_shows_a_call_result(debug):
    d = debug(EXAMPLE)
    d.wait()
    _at_line(d, 5)
    assert _view(d.do(d.session.expr_over)) == ("4", "4", "after")


def test_E_from_an_assignment_shows_the_stored_value(debug):
    d = debug("def sq(n):\n    return n * n\n\nx = sq(3) + 1\nprint(x)\n")
    d.wait()
    _at_line(d, 4)
    assert _view(d.do(d.session.expr_over)) == ("x = 10", "x = 10", "before")
    state = d.do(d.session.expr_over)
    assert (state.line, state.stack[0].inline) == (5, None)


def test_E_after_two_pieces_keeps_values_in_line(debug):
    d = debug("def sq(n):\n    return n * n\n\nx = sq(3) + sq(4)\n")
    d.wait()
    _at_line(d, 4)
    d.do(d.session.expr_into)                     # before the whole sum
    d.do(d.session.expr_into)                     # before sq(3)
    assert _view(d.do(d.session.expr_over)) == ("x = 9 + sq(4)", "9", "after")
    d.do(d.session.expr_into)                     # before sq(4)
    assert _view(d.do(d.session.expr_over)) == ("x = 9 + 16", "16", "after")


def test_caller_keeps_its_progress_while_inside_a_call(debug):
    d = debug(EXAMPLE)
    d.wait()
    _at_line(d, 5)
    for _ in range(5):
        state = d.do(d.session.expr_into)
    assert state.func == "my_func"
    assert _view(state, 1) == ("my_func(2)", "my_func(2)", "before")


LOOP = "total = 0\nfor i in range(3):\n    total += i\nprint(total)\n"


def test_E_on_a_loop_header_runs_the_whole_loop(debug):
    d = debug(LOOP)
    d.wait()
    _at_line(d, 2)
    state = d.do(d.session.expr_over)
    assert state.line == 4
    assert dict((k, v.text) for k, v in state.stack[0].locals)["total"] == "3"


def test_E_stops_at_a_breakpoint_inside_the_loop(debug):
    d = debug(LOOP)
    d.wait()
    _at_line(d, 2)
    d.session.breakpoints.set(d.path, 3)
    assert d.do(d.session.expr_over).line == 3


def test_or_short_circuits_without_running_the_rest(debug):
    d = debug("def boom():\n    raise RuntimeError\n\nok = True or boom()\nprint(ok)\n")
    d.wait()
    _at_line(d, 4)
    seen = [_view(d.do(d.session.expr_into)) for _ in range(5)]
    assert seen[-3:] == [
        ("ok = True or boom()", "True", "after"),
        ("ok = True or boom()", "True or boom()", "before"),   # True settles it
        ("ok = True", "ok = True", "before"),
    ]
    assert d.do(d.session.cont).message == "Program finished."


def test_n_from_mid_expression_finishes_the_line(debug):
    d = debug(EXAMPLE)
    d.wait()
    _at_line(d, 5)
    d.do(d.session.expr_into)
    state = d.do(d.session.step_over)
    assert (state.func, state.stack[0].inline) == ("<module>", None)


def test_without_instrumentation_e_steps_by_line(debug):
    d = debug(EXAMPLE, instrument=False)
    d.wait()
    state = d.do(d.session.expr_into)
    assert (state.line, state.stack[0].inline) == (4, None)


VARIETY = '''\
"""Docstring before a future import."""
from __future__ import annotations
from dataclasses import dataclass

@dataclass
class P:
    """A point."""
    x: int
    y: int = 0
    def norm(self) -> int:
        return abs(self.x) + abs(self.y)

def gen(n):
    for i in range(n):
        yield i * i

data = {"a": [1, 2, 3], **{"b": (4, 5)}}
squares = [v * 2 for v in data["a"] if v > 1]
first, *rest = data["a"][1:]
label = f"{sum(gen(4)):>5}|{P(3, -4).norm()}"
pick = (lambda k: data[k])("b")
if (m := len(rest)) == 1 and not None:
    m += 1
try:
    1 / 0
except ZeroDivisionError as exc:
    err = type(exc).__name__
match P(1, 2):
    case P(x=1, y=y):
        m -= y
print(squares, first, rest, label, pick, m, err, P.__doc__, P.norm.__annotations__)
'''


def _step_all(d, command) -> None:
    state = d.wait()
    while state.event == "line":
        state = d.do(command)
    assert state.message == "Program finished."


def test_stepping_every_piece_leaves_behaviour_unchanged(debug, tmp_path):
    expected = None
    for name in ("expr_into", "expr_over"):
        d = debug(VARIETY)
        _step_all(d, getattr(d.session, name))
        if expected is None:
            expected = subprocess.run(
                [sys.executable, "main.py"], cwd=tmp_path, capture_output=True, text=True, check=True
            ).stdout.strip()
        assert d.output.strip().splitlines()[-1] == expected


def test_e_and_E_keys_draw_on_the_source_line(tmp_path):
    async def script(app, pilot):
        app.session.breakpoints.set(app.session.path, 5)
        app._act_continue_()
        await _until(pilot, lambda: app.state and app.state.line == 5)
        for key in "eeee":
            before = app.state
            await pilot.press(key)
            await _until(pilot, lambda: app.state is not before)
        assert app.source._line_text(5).plain.endswith("my_func(2)")
        before = app.state
        await pilot.press("E")
        await _until(pilot, lambda: app.state is not before)
        assert app.source._line_text(5).plain.rstrip().endswith(" 4")
        assert "my_func(2) → 4" in str(app.expr._body.content)

    run_ui(tmp_path, script, EXAMPLE)




def test_string_literals_keep_their_quotes_but_values_use_double(debug):
    d = debug("x = 'a'\ny = (x + 'b', 'c')\n")
    d.wait()
    _at_line(d, 2)
    d.do(d.session.expr_into)                     # before the tuple
    d.do(d.session.expr_into)                     # before x + 'b'
    d.do(d.session.expr_into)                     # before x
    assert _view(d.do(d.session.expr_over)) == ("y = (\"a\" + 'b', 'c')", '"a"', "after")
    d.do(d.session.expr_into)                     # before 'b'
    assert _view(d.do(d.session.expr_over)) == ("y = (\"a\" + 'b', 'c')", "'b'", "after")
    d.do(d.session.expr_over)                     # before the sum itself
    assert _view(d.do(d.session.expr_over)) == ("y = (\"ab\", 'c')", '"ab"', "after")
