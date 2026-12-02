from test_ui import _console, _until, run_ui

PROGRAM = """\
def inner(x):
    y = x * 10
    return y

def outer():
    x = 5
    label = "outer"
    return inner(x + 1)

outer()
"""


def _pause_in_inner(d):
    d.wait()
    d.session.breakpoints.set(d.path, 3)
    state = d.do(d.session.cont)
    assert [f.func for f in state.stack[:2]] == ["inner", "outer"]
    return state


def test_print_evaluates_in_selected_frame(debug):
    d = debug(PROGRAM)
    _pause_in_inner(d)
    assert d.session.evaluate("x") == "6"
    assert d.session.evaluate("x", 1) == "5"
    assert d.session.evaluate("label", 1) == "'outer'"
    assert d.session.evaluate("label", 0).startswith("NameError")
    assert d.session.evaluate("x", 9) == "<not paused>"


def test_watches_evaluate_in_selected_frame(debug):
    d = debug(PROGRAM)
    d.session.add_watch("x")
    _pause_in_inner(d)
    assert [w.value.text for w in d.session.watch_values(0)] == ["6"]
    assert [w.value.text for w in d.session.watch_values(1)] == ["5"]


def test_watch_change_marks_only_in_innermost_frame(debug):
    d = debug("n = 1\nn = 2\nn = 3\n")
    d.wait()
    d.session.add_watch("n")
    d.do(d.session.step_over)
    state = d.do(d.session.step_over)
    assert state.watches[0].changed
    assert d.session.watch_values(0)[0].changed


def test_nothing_evaluates_while_running_or_finished(debug):
    d = debug("x = 1\n")
    d.session.add_watch("x")
    d.run_to_end()
    assert d.session.evaluate("1 + 1") == "<not paused>"
    assert d.session.watch_values(0) == []


def test_u_then_print_and_display_use_caller(tmp_path):
    async def script(app, pilot):
        app.session.breakpoints.set(app.session.path, 3)
        app._act_continue_()
        await _until(pilot, lambda: app.state and app.state.line == 3)
        app._run_command("display x")
        assert [w.value.text for w in app._watches] == ["6"]
        await pilot.press("u")
        assert app.frame_index == 1
        assert [w.value.text for w in app._watches] == ["5"]
        app._run_command("print x + label")
        await _until(pilot, lambda: "TypeError" in _console(app))
        app._run_command("print label")
        await _until(pilot, lambda: "label = 'outer'" in _console(app))
        await pilot.press("d")
        assert [w.value.text for w in app._watches] == ["6"]

    run_ui(tmp_path, script, PROGRAM)


def test_outer_frames_are_described_on_demand(debug):
    d = debug(PROGRAM)
    state = _pause_in_inner(d)
    assert [name for name, _ in state.stack[0].locals] == ["x", "y"]
    assert all(f.locals is None for f in state.stack[1:])
    assert {name: v.text for name, v in d.session.frame_locals(1)} == {"x": "5", "label": "'outer'"}
    module = {name for name, _ in d.session.frame_locals(2)}
    assert {"inner", "outer"} <= module
    assert not any(name.startswith("__") for name in module)


def test_u_shows_caller_locals(tmp_path):
    async def script(app, pilot):
        app.session.breakpoints.set(app.session.path, 3)
        app._act_continue_()
        await _until(pilot, lambda: app.state and app.state.line == 3)
        await pilot.press("u")
        assert {name for name, _ in app.state.stack[1].locals} == {"x", "label"}

    run_ui(tmp_path, script, PROGRAM)
