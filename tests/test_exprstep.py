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
