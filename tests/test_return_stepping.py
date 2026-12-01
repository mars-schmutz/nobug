"""Leaving a function by stepping must land back in its caller, even when the
caller is in the middle of its own last line (no further line event comes)."""

NESTED = """\
def helper():
    return 5

def main():
    print(helper())

main()
print("after")
"""


def _at(d, func, line):
    state = d.wait()
    while (state.func, state.line) != (func, line):
        state = d.do(d.session.step_into)
    return state


def test_step_over_return_lands_in_mid_line_caller(debug):
    d = debug(NESTED)
    _at(d, "helper", 2)
    state = d.do(d.session.step_over)
    assert (state.func, state.line) == ("main", 5)


def test_step_out_lands_in_mid_line_caller(debug):
    d = debug(NESTED)
    _at(d, "helper", 2)
    state = d.do(d.session.step_out)
    assert (state.func, state.line) == ("main", 5)


def test_stepping_on_from_caller_continues_normally(debug):
    d = debug(NESTED)
    _at(d, "helper", 2)
    d.do(d.session.step_over)                      # main:5
    state = d.do(d.session.step_over)              # main returns -> <module>:7
    assert (state.func, state.line) == ("<module>", 7)
    state = d.do(d.session.step_over)
    assert (state.func, state.line) == ("<module>", 8)


def test_step_over_return_in_assignment_caller(debug):
    d = debug("def f():\n    return 3\n\nx = f()\ny = x + 1\n")
    _at(d, "f", 2)
    state = d.do(d.session.step_over)
    assert (state.func, state.line) == ("<module>", 4)
    state = d.do(d.session.step_over)
    assert state.line == 5


def test_step_over_recursive_return(debug):
    d = debug("def fact(n):\n    if n <= 1:\n        return 1\n    return n * fact(n - 1)\n\nprint(fact(4))\n")
    d.wait()
    d.session.breakpoints.set(d.path, 4, "n == 2")
    d.do(d.session.cont)
    d.session.breakpoints.clear(d.path, 4)
    state = d.do(d.session.step_over)
    assert (state.func, state.line) == ("fact", 4)
    assert dict((k, v.text) for k, v in state.stack[0].locals)["n"] == "3"
    assert ("fact(n - 1)", "1") in [(s.text, s.value_text) for s in state.ran_steps]


def test_step_over_raise_lands_in_callers_handler(debug):
    src = """\
    def bad():
        raise ValueError("x")

    def main():
        try:
            bad()
        except ValueError:
            print("caught")

    main()
    """
    d = debug(src)
    _at(d, "bad", 2)
    state = d.do(d.session.step_over)
    assert state.func == "main"
    assert state.line in (6, 7)


def test_step_over_uncaught_raise_reaches_post_mortem(debug):
    d = debug("def bad():\n    raise ValueError('x')\n\nbad()\n")
    _at(d, "bad", 2)
    state = d.do(d.session.step_over)
    while state.event == "line":
        state = d.do(d.session.step_over)
    assert state.event == "exception"
    assert "ValueError: x" in state.message


def test_step_over_last_module_line_finishes(debug):
    d = debug("x = 1\n")
    d.wait()
    assert d.do(d.session.step_over).event == "finished"
