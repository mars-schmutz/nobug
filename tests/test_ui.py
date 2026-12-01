import asyncio
import time

from nobug.engine.session import DebugSession
from nobug.ui.app import NobugApp

PROGRAM = """\
total = 0
for i in range(3):
    total += i
print(total)
"""


async def _until(pilot, predicate) -> None:
    deadline = time.monotonic() + 5
    while not predicate():
        if time.monotonic() > deadline:
            raise TimeoutError
        await pilot.pause(0.02)


def run_ui(tmp_path, script, program: str = PROGRAM):
    """Run *script* (an async fn of ``(app, pilot)``) against *program* in a headless app."""
    path = tmp_path / "main.py"
    path.write_text(program)

    async def main():
        app = NobugApp(DebugSession(str(path)))
        async with app.run_test(size=(140, 45)) as pilot:
            await _until(pilot, lambda: app.state is not None)
            await script(app, pilot)
            await pilot.press("q")

    asyncio.run(main())


def test_step_keys_move_current_line(tmp_path):
    async def script(app, pilot):
        await pilot.press("n")
        await _until(pilot, lambda: app.state and app.state.line == 2)
        assert app.source.current_line == 2

    run_ui(tmp_path, script)


def test_break_command_then_continue(tmp_path):
    async def script(app, pilot):
        await pilot.press(":", *"break 4", "enter")
        assert app.session.breakpoints.lines_for(app.source.file) == {4: True}
        await pilot.press("c")
        await _until(pilot, lambda: app.state and app.state.line == 4)

    run_ui(tmp_path, script)


def test_crash_pauses_for_inspection(tmp_path):
    async def script(app, pilot):
        await pilot.press("c")
        await _until(pilot, lambda: app.state and app.state.event == "exception")
        assert app.source.current_line == 3
        await pilot.press("c")
        await _until(pilot, lambda: app.state is None)

    run_ui(tmp_path, script, "total = 0\nitems = []\nprint(total / len(items))\n")


def test_restart_keeps_module_mode(tmp_path, monkeypatch):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "run.py").write_text("from . import __name__ as parent\nprint(parent)\n")
    monkeypatch.chdir(tmp_path)

    async def main():
        app = NobugApp(DebugSession.for_module("pkg.run"))
        async with app.run_test(size=(140, 45)) as pilot:
            await _until(pilot, lambda: app.state is not None)
            await pilot.press(":", *"restart", "enter")
            await _until(pilot, lambda: app.state is not None and app.session.module == "pkg.run")
            await pilot.press("c")
            await _until(pilot, lambda: app.state is None)
            await pilot.press("q")

    asyncio.run(main())


def _console(app) -> str:
    return "\n".join(strip.text for strip in app.out.lines)


def test_breakpoint_commands(tmp_path):
    (tmp_path / "other.py").write_text("x = 1\n")

    async def script(app, pilot):
        async def cmd(text):  # typing is covered elsewhere; it's ~0.1s per key in the pilot
            app._run_command(text)
            await pilot.pause()

        await cmd("break 3")
        await cmd("break 4 if total > 1")
        await cmd("break other.py:1")
        await cmd("disable 1")
        await cmd("break")
        listing = _console(app)
        assert "1 at main.py:3  (disabled)" in listing
        assert "2 at main.py:4 if total > 1" in listing
        assert "3 at other.py:1" in listing
        assert app.source._breakpoints == {3: False, 4: True}

        await cmd("clear 2")
        await cmd("clear :3")
        assert app.source._breakpoints == {}
        await cmd("clear 9")
        assert "no breakpoint number 9" in _console(app)
        assert [b.number for b in app.session.breakpoints.all()] == [3]

    run_ui(tmp_path, script)


def test_b_key_reports_number(tmp_path):
    async def script(app, pilot):
        await pilot.press("j", "j", "b")
        await pilot.pause()
        assert "Breakpoint 1 at main.py:3" in _console(app)
        assert app.source._breakpoints == {3: True}
        await pilot.press("b")
        await pilot.pause()
        assert "Cleared breakpoint at main.py:3" in _console(app)

    run_ui(tmp_path, script)


def test_large_file_renders_only_visible_lines(tmp_path):
    program = "".join(f"x{i} = {i}\n" for i in range(3000))

    async def script(app, pilot):
        source = app.source
        rendered: list[int] = []
        original = source._line_text
        source._line_text = lambda idx: rendered.append(idx) or original(idx)

        await pilot.press("j")
        await pilot.pause()
        assert 0 < len(rendered) <= 2 * source.size.height

        await pilot.press("G")
        await pilot.pause()
        assert source.cursor_line == 3000
        assert source.scroll_offset.y > 2900
        assert 3000 in rendered[-source.size.height:]

    run_ui(tmp_path, script, program)
