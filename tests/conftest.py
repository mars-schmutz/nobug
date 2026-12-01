import textwrap
import time
from collections.abc import Callable

import pytest

from nobug.engine.session import DebugSession
from nobug.engine.state import PauseState

TIMEOUT = 10.0


class Driver:
    """Runs a script under DebugSession headlessly, one pause at a time."""

    def __init__(self, session: DebugSession) -> None:
        self.session = session
        self.path = session.path
        self.output = ""

    def wait(self) -> PauseState:
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            self.output += self.session.drain_output()
            state = self.session.poll_state()
            if state is not None:
                self.output += self.session.drain_output()
                return state
            time.sleep(0.001)
        raise TimeoutError("debuggee never paused or finished")

    def do(self, command: Callable[[], None]) -> PauseState:
        command()
        return self.wait()

    def run_to_end(self) -> PauseState:
        state = self.wait()
        while state.event != "finished":
            state = self.do(self.session.cont)
        return state

    def wait_for_input(self) -> None:
        deadline = time.monotonic() + TIMEOUT
        while not self.session.wants_input():
            if time.monotonic() > deadline:
                raise TimeoutError("debuggee never asked for input")
            time.sleep(0.001)

    def close(self) -> None:
        self.session.terminate()


@pytest.fixture
def debug(tmp_path):
    """``debug(source, **session_kwargs)`` writes *source* to a file and returns
    a started :class:`Driver`. Extra files can be added via ``files={name: src}``."""
    drivers: list[Driver] = []

    def start(source: str, files: dict[str, str] | None = None, **kwargs) -> Driver:
        for name, src in (files or {}).items():
            (tmp_path / name).write_text(textwrap.dedent(src))
        path = tmp_path / "main.py"
        path.write_text(textwrap.dedent(source))
        session = DebugSession(str(path), **kwargs)
        session.start()
        driver = Driver(session)
        drivers.append(driver)
        return driver

    yield start
    for d in drivers:
        d.close()
