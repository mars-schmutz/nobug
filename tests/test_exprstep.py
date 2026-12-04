PROGRAM = """\
def double(n):
    return n * 2

a = 3
b = a + 4
c = double(b) + a
print(c)
"""


def _step_to(d, line):
    state = d.wait()
    while state.line != line:
        state = d.do(d.session.step_over)
    return state


def test_predicts_pure_subexpressions(debug):
    d = debug(PROGRAM)
    state = _step_to(d, 5)
    assert ("a", "3") in [(s.text, s.value_text) for s in state.expr_steps]
    assert state.line_result.value_text == "7"


def test_calls_are_not_predicted(debug):
    d = debug(PROGRAM)
    state = _step_to(d, 6)
    assert all("double(" not in s.text for s in state.expr_steps)


def test_step_over_records_call_result(debug):
    d = debug(PROGRAM)
    _step_to(d, 6)
    state = d.do(d.session.step_over)
    assert ("double(b)", "14") in [(s.text, s.value_text) for s in state.ran_steps]


def test_no_instrument_has_no_recorded_values(debug):
    d = debug(PROGRAM, instrument=False)
    _step_to(d, 6)
    state = d.do(d.session.step_over)
    assert state.ran_steps == []


def test_instrumentation_preserves_semantics(debug):
    src = """\
    calls = []
    def f(x):
        calls.append(x)
        return x
    r = f(0) and f(1)
    s = [f(i) for i in range(3) if i % 2 == 0]
    t = f"{f(5):>3}"
    print(calls, r, s, repr(t))
    """
    outputs = []
    for instrument in (False, True):
        d = debug(src, instrument=instrument)
        d.run_to_end()
        outputs.append(d.output)
    assert outputs[0] == outputs[1]
    assert "[0, 0, 2, 5] 0 [0, 2] '  5'" in outputs[0]


HELPER = """\
def triple(n):
    return n * 3

def run(n):
    value = triple(n) + 1
    return value
"""


def test_records_call_results_in_imported_module(debug):
    d = debug("import helper\nprint(helper.run(2))\n", files={"helper.py": HELPER})
    d.wait()
    d.do(d.session.step_over)
    state = d.do(d.session.step_into)
    while (state.func, state.line) != ("run", 5):
        state = d.do(d.session.step_over)
    state = d.do(d.session.step_over)
    assert ("triple(n)", "6") in [(s.text, s.value_text) for s in state.ran_steps]


def test_imported_package_semantics_unchanged(debug, tmp_path):
    (tmp_path / "pkg").mkdir()
    files = {
        "pkg/__init__.py": "from .util import shout\nNAME = __name__\n",
        "pkg/util.py": "def shout(s):\n    return s.upper() + '!'\n",
    }
    src = "import pkg\nfrom pkg import util\nprint(pkg.shout('hi'), pkg.NAME, util.__package__, util.__spec__.name)\n"
    outputs = []
    for instrument in (False, True):
        d = debug(src, files=files, instrument=instrument)
        d.run_to_end()
        outputs.append(d.output.splitlines()[-1])
    assert outputs[0] == outputs[1] == "HI! pkg pkg pkg.util"


def test_instrumented_modules_not_cached_as_bytecode(debug, tmp_path):
    d = debug("import helper\nhelper.run(1)\n", files={"helper.py": HELPER})
    d.run_to_end()
    assert not (tmp_path / "__pycache__").exists()


def test_syntax_error_in_imported_module_surfaces(debug):
    d = debug("import broken\n", files={"broken.py": "def oops(:\n    pass\n"})
    state = d.run_to_end()
    assert "SyntaxError" in state.message or "SyntaxError" in d.output
    assert "instrumentation disabled" not in d.output


def test_syntax_error_in_main_script(debug):
    d = debug("x = (\n")
    state = d.wait()
    assert state.event == "finished"
    assert state.message.startswith("Could not load")


def _ran(state):
    return dict((s.text, s.value_text) for s in state.ran_steps)


FACT = """\
def fact(n):
    if n <= 1:
        return 1
    result = n * fact(n - 1)
    return result

print(fact(4))
"""


def test_recursion_keeps_each_calls_values(debug):
    d = debug(FACT)
    d.wait()
    d.session.breakpoints.set(d.path, 4, "n == 4")
    d.do(d.session.cont)
    ran = _ran(d.do(d.session.step_over))
    assert (ran["n"], ran["n - 1"], ran["fact(n - 1)"]) == ("4", "3", "6")


def test_inner_recursive_call_shows_its_own_values(debug):
    d = debug(FACT)
    d.wait()
    d.session.breakpoints.set(d.path, 4, "n == 2")
    d.do(d.session.cont)
    ran = _ran(d.do(d.session.step_over))
    assert (ran["n"], ran["fact(n - 1)"]) == ("2", "1")


def test_step_over_yield_line_shows_values(debug):
    src = """\
    def double(x):
        return x * 2

    def gen():
        for i in range(3):
            yield double(i)

    total = sum(gen())
    print(total)
    """
    d = debug(src)
    d.wait()
    d.session.breakpoints.set(d.path, 6)
    d.do(d.session.cont)
    d.do(d.session.cont)                   # second pass: i == 1
    d.session.breakpoints.clear(d.path, 6)
    ran = _ran(d.do(d.session.step_over))
    assert (ran["i"], ran["double(i)"]) == ("1", "2")


def test_returned_frames_are_released(debug):
    src = """\
    def f(x):
        return x + 1

    for i in range(1000):
        f(i)
    print("done")
    """
    d = debug(src)
    d.wait()
    d.session.breakpoints.set(d.path, 6)
    d.do(d.session.cont)
    recorder = d.session._frames[0].f_globals["__nobug_record__"]
    assert len(recorder._values) <= 2   # just the module frame (+ at most one other)


def test_string_literals_with_escaped_quotes_display_like_thonny():
    import ast

    from nobug.engine.exprstep.instrument import NodeInfo
    from nobug.engine.exprstep.live import _shown

    cases = {
        r"'this won\'t work'": "\"this won't work\"",
        r'"he says \"no\" loudly"': "'he says \"no\" loudly'",
        "'he says \"yes\" loudly'": "'he says \"yes\" loudly'",
        r"'a\\'": r"'a\\'",
        r"r'a\'b'": r"r'a\'b'",
    }
    for src, shown in cases.items():
        node = NodeInfo((1, 0, 1, len(src)), src, literal=True)
        assert _shown(node, ast.literal_eval(src)) == shown
