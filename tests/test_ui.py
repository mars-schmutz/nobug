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
        assert app.session.breakpoints.lines_for(app.source.file) == {4}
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
