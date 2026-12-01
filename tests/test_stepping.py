PROGRAM = """\
def add(a, b):
    total = a + b
    return total

x = 1
y = add(x, 2)
z = y * 10
print(z)
"""


def test_first_pause_is_first_line(debug):
    d = debug(PROGRAM)
    state = d.wait()
    assert (state.event, state.line, state.func) == ("line", 1, "<module>")


def test_step_into_enters_call(debug):
    d = debug(PROGRAM)
    d.wait()
    d.do(d.session.step_over)                  # line 5
    d.do(d.session.step_over)                  # line 6
    state = d.do(d.session.step_into)
    assert (state.line, state.func) == (2, "add")
    assert [f.func for f in state.stack] == ["add", "<module>"]


def test_step_over_skips_call(debug):
    d = debug(PROGRAM)
    d.wait()
    for _ in range(2):
        d.do(d.session.step_over)
    state = d.do(d.session.step_over)
    assert (state.line, state.func) == (7, "<module>")


def test_step_out_returns_to_caller(debug):
    d = debug(PROGRAM)
    d.wait()
    for _ in range(2):
        d.do(d.session.step_over)
    d.do(d.session.step_into)
    state = d.do(d.session.step_out)
    assert state.func == "<module>"
    assert state.line in (6, 7)


def test_locals_and_changes(debug):
    d = debug(PROGRAM)
    d.wait()
    for _ in range(3):
        state = d.do(d.session.step_over)
    module = state.stack[0]
    assert dict((k, v.text) for k, v in module.locals)["y"] == "3"
    assert "y" in module.changed


def test_runs_to_completion_with_output(debug):
    d = debug(PROGRAM)
    state = d.run_to_end()
    assert state.message == "Program finished."
    assert "30" in d.output


def test_unhandled_exception_ends_program_after_post_mortem(debug):
    d = debug("x = 1\nraise ValueError('boom')\n")
    state = d.run_to_end()
    assert state.message == "Program ended with ValueError: boom"


def test_stdin_round_trip(debug):
    d = debug("name = input('who? ')\nprint('hi', name)\n")
    d.wait()
    d.session.cont()
    d.wait_for_input()
    d.session.provide_input("ada")
    d.wait()
    assert "hi ada" in d.output


def test_quit_terminates(debug):
    d = debug(PROGRAM)
    d.wait()
    state = d.do(d.session.quit)
    assert state.message == "Program terminated."


def test_restart_reimports_edited_user_module(debug, tmp_path):
    files = {"helper.py": "VALUE = 1\n"}
    first = debug("import helper\nprint('value', helper.VALUE)\n", files=files)
    first.run_to_end()
    (tmp_path / "helper.py").write_text("VALUE = 22\n")  # new size: same-second edits reuse .pyc otherwise
    second = debug("import helper\nprint('value', helper.VALUE)\n")
    second.run_to_end()
    assert "value 1" in first.output
    assert "value 22" in second.output


def test_does_not_step_into_site_packages(debug, tmp_path):
    site = tmp_path / "venv" / "lib" / "site-packages"
    site.mkdir(parents=True)
    (site / "thirdparty.py").write_text("def helper():\n    return 42\n")
    d = debug(f"import sys\nsys.path.insert(0, {str(site)!r})\nimport thirdparty\nx = thirdparty.helper()\nprint(x)\n")
    state = d.wait()
    while state.line != 4:
        state = d.do(d.session.step_over)
    state = d.do(d.session.step_into)
    assert (state.func, state.line) == ("<module>", 5)
