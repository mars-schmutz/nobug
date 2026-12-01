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
    assert d.session.toggle_breakpoint(d.path, 3).line == 3
    assert d.session.toggle_breakpoint(d.path, 3) is None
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


import pytest

from nobug.engine.breakpoints import Breakpoints, parse_location


def test_numbers_are_stable_and_never_reused(tmp_path):
    f = str(tmp_path / "a.py")
    bps = Breakpoints()
    assert [bps.set(f, n).number for n in (5, 9)] == [1, 2]
    assert bps.set(f, 5, "x > 1").number == 1          # updating keeps the number
    bps.clear_number(1)
    assert bps.set(f, 5).number == 3                    # a new one gets a new number
    assert [b.number for b in bps.all()] == [2, 3]


def test_enable_disable_and_errors(tmp_path):
    f = str(tmp_path / "a.py")
    bps = Breakpoints()
    bps.set(f, 5)
    assert bps.set_enabled(1, False).enabled is False
    assert bps.lines_for(f) == {5: False}
    assert bps.set(f, 5).enabled is True                # setting again re-enables
    with pytest.raises(ValueError):
        bps.set_enabled(7, True)
    with pytest.raises(ValueError):
        bps.clear_number(7)


def test_snapshot_restore_keeps_numbering(tmp_path):
    f = str(tmp_path / "a.py")
    old = Breakpoints()
    old.set(f, 1)
    old.set(f, 2)
    old.set_enabled(2, False)
    new = Breakpoints()
    new.restore(old.snapshot())
    assert [(b.number, b.line, b.enabled) for b in new.all()] == [(1, 1, True), (2, 2, False)]
    assert new.set(f, 3).number == 3


def test_parse_location(tmp_path, monkeypatch):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("")
    cur = str(tmp_path / "main.py")
    assert parse_location("12", cur, []) == (cur, 12)
    assert parse_location(":12", cur, []) == (cur, 12)
    assert parse_location("pkg/mod.py:3", cur, [str(tmp_path)]) == (str(tmp_path / "pkg" / "mod.py"), 3)
    monkeypatch.chdir(tmp_path / "pkg")
    assert parse_location("mod.py:4", cur, []) == (str(tmp_path / "pkg" / "mod.py"), 4)
    for bad in ("x", "nofile.py:3", "mod.py:"):
        with pytest.raises(ValueError):
            parse_location(bad, cur, [str(tmp_path)])


def test_disabled_breakpoint_is_skipped(debug):
    d = debug(PROGRAM)
    d.wait()
    d.session.breakpoints.set(d.path, 3)
    d.session.breakpoints.set(d.path, 4)
    d.session.breakpoints.set_enabled(1, False)
    assert d.do(d.session.cont).line == 4
