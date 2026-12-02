PROGRAM = """\
def average(values):
    total = sum(values)
    return total / len(values)

def report(groups):
    for name, values in groups.items():
        print(name, average(values))

report({"a": [1, 2], "b": []})
"""


def _crash(d):
    state = d.wait()
    while state.event == "line":
        state = d.do(d.session.cont)
    return state


def test_pauses_at_raising_frame_with_stack(debug):
    d = debug(PROGRAM)
    state = _crash(d)
    assert (state.event, state.func, state.line) == ("exception", "average", 3)
    assert [f.func for f in state.stack] == ["average", "report", "<module>"]
    assert [f.line for f in state.stack] == [3, 7, 9]
    assert dict((k, v.text) for k, v in d.session.frame_locals(1))["name"] == "'b'"


def test_traceback_message_hides_nobug_frames(debug):
    d = debug(PROGRAM)
    state = _crash(d)
    assert "ZeroDivisionError: division by zero" in state.message
    assert "nobug" not in state.message.replace(d.path, "")
    assert "session.py" not in state.message


def test_inspect_at_crash(debug):
    d = debug(PROGRAM)
    d.session.add_watch("len(values)")
    state = _crash(d)
    assert state.watches[0].value.text == "0"
    assert d.session.evaluate("total") == "0"


def test_continue_from_crash_ends_program(debug):
    d = debug(PROGRAM)
    _crash(d)
    state = d.do(d.session.cont)
    assert state.event == "finished"
    assert state.message == "Program ended with ZeroDivisionError: division by zero"


def test_quit_from_crash_ends_program(debug):
    d = debug(PROGRAM)
    _crash(d)
    assert d.do(d.session.quit).event == "finished"


def test_caught_exception_does_not_pause(debug):
    d = debug("try:\n    1 / 0\nexcept ZeroDivisionError:\n    pass\nprint('ok')\n")
    state = _crash(d)
    assert (state.event, state.message) == ("finished", "Program finished.")


def test_sys_exit_does_not_pause(debug):
    d = debug("import sys\nsys.exit(3)\n")
    state = _crash(d)
    assert (state.event, state.message) == ("finished", "Program exited (code 3).")


def test_error_inside_stdlib_pauses_at_user_line(debug):
    d = debug("import json\n\ndata = json.loads('{')\n")
    state = _crash(d)
    assert (state.event, state.line, state.func) == ("exception", 3, "<module>")
    assert "JSONDecodeError" in state.message


def test_error_in_imported_module(debug):
    d = debug(
        "import helper\nhelper.boom(5)\n",
        files={"helper.py": "def boom(n):\n    raise RuntimeError(n)\n"},
    )
    state = _crash(d)
    assert (state.func, state.line) == ("boom", 2)
    assert state.file.endswith("helper.py")
