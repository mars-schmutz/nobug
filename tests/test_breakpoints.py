PROGRAM = """\
total = 0
for i in range(5):
    total += i
print(total)
"""


def test_breakpoint_stops_on_continue(debug):
    d = debug(PROGRAM)
    d.wait()
    d.session.toggle_breakpoint(d.path, 4)
    state = d.do(d.session.cont)
    assert state.line == 4
    assert dict((k, v.text) for k, v in state.stack[0].locals)["total"] == "10"


def test_conditional_breakpoint(debug):
    d = debug(PROGRAM)
    d.wait()
    d.session.breakpoints.set(d.path, 3, "i == 3")
    state = d.do(d.session.cont)
    assert dict((k, v.text) for k, v in state.stack[0].locals)["i"] == "3"
    assert d.do(d.session.cont).event == "finished"


def test_toggle_removes_breakpoint(debug):
    d = debug(PROGRAM)
    d.wait()
    assert d.session.toggle_breakpoint(d.path, 3) is True
    assert d.session.toggle_breakpoint(d.path, 3) is False
    assert d.do(d.session.cont).event == "finished"


def test_breakpoint_in_imported_module(debug):
    d = debug(
        "import helper\nprint(helper.double(4))\n",
        files={"helper.py": "def double(n):\n    return n * 2\n"},
    )
    d.wait()
    helper = d.path.replace("main.py", "helper.py")
    d.session.toggle_breakpoint(helper, 2)
    state = d.do(d.session.cont)
    assert (state.func, state.line) == ("double", 2)


def test_run_to_line(debug):
    d = debug(PROGRAM)
    d.wait()
    d.session.run_to(d.path, 4)
    state = d.wait()
    assert state.line == 4


def test_watch_values_and_changes(debug):
    d = debug(PROGRAM)
    d.wait()
    d.session.add_watch("total * 2")
    d.session.breakpoints.set(d.path, 3)
    first = d.do(d.session.cont)
    second = d.do(d.session.cont)
    assert first.watches[0].value.text == "0"
    assert second.watches[0].value.text == "0"   # total += 0 on the first pass
    third = d.do(d.session.cont)
    assert third.watches[0].value.text == "2"
    assert third.watches[0].changed
