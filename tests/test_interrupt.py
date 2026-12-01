import time

from test_ui import _until, run_ui

LOOP = """\
import time
count = 0
while True:
    count += 1
    if count % 1000 == 0:
        time.sleep(0.001)
"""


def test_interrupt_pauses_infinite_loop(debug):
    d = debug(LOOP)
    d.wait()
    assert d.session.interrupt() is False         # already paused
    d.session.cont()
    time.sleep(0.1)
    state = d.do(d.session.interrupt)
    assert state.event == "line" and 3 <= state.line <= 6
    count = int(dict((k, v.text) for k, v in state.stack[0].locals)["count"])
    assert count > 0
    # Continuing runs on instead of pausing straight away again.
    d.session.cont()
    time.sleep(0.05)
    assert not d.session.paused
    assert int(dict((k, v.text) for k, v in d.do(d.session.interrupt).stack[0].locals)["count"]) > count


def test_interrupt_inside_function(debug):
    d = debug("""\
        def spin():
            n = 0
            while n >= 0:
                n += 1

        spin()
        """)
    d.wait()
    d.session.cont()
    time.sleep(0.05)
    state = d.do(d.session.interrupt)
    assert state.func == "spin" and state.line in (3, 4)


def test_interrupt_after_finish_is_ignored(debug):
    d = debug("x = 1\n")
    d.run_to_end()
    assert d.session.interrupt() is False


def test_ctrl_c_and_i_pause_the_program(tmp_path):
    async def script(app, pilot):
        for key in ("ctrl+c", "i"):
            # Not pilot.press("c"): with the program busy, the pilot's wait for
            # idle takes ~2s, though the app itself stays responsive.
            app._act_continue_()
            await _until(pilot, lambda: not app.session.paused)
            await pilot.press(key)
            await _until(pilot, lambda: app.session.paused and app.state.line in (3, 4, 5, 6))
        assert app.is_running

    run_ui(tmp_path, script, LOOP)
