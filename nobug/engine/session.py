"""DebugSession: owns the debuggee thread and assembles pauses.

Public surface used by the UI:

    start()                         launch the program (stops at the first line)
    poll_state() -> PauseState|None pending pause, if any (non-blocking)
    step_into/over/out/cont()       resume commands (only while paused)
    run_to(file, line)              continue until a line (one-shot)
    toggle_breakpoint / clear       via .breakpoints
    add_watch / remove_watch        via .watches
    evaluate(expr) -> str           one-off eval in the current frame
    drain_output() -> str           captured stdout/stderr since last drain
    wants_input() / provide_input() program stdin, fed from the UI
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import threading
import traceback
from types import CodeType, FrameType, ModuleType, TracebackType

from ..ipc import Bridge
from .breakpoints import Breakpoint, Breakpoints, normalize
from .commands import Command
from .exprstep import RECORDER_NAME, instrument_source, resolve_line, resolve_line_result
from .exprstep.instrument import recorder_globals
from .exprstep.live import render as render_inline
from .importhook import InstrumentingFinder
from .target import find_module_file
from .state import FrameSnapshot, PauseState, ValueRepr, WatchValue, describe
from .tracer import DebuggeeExit, Tracer
from .venv import find_venv, site_packages
from .watches import Watches


class _StreamProxy:
    """Routes the debuggee's stdout/stderr into the session's output buffer."""

    def __init__(self, session: "DebugSession") -> None:
        self._session = session

    def write(self, text: str) -> int:
        self._session._emit_output(text)
        return len(text)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


class _StdinProxy:
    """Blocks the debuggee on input() until the UI supplies a line."""

    def __init__(self, session: "DebugSession") -> None:
        self._session = session

    def readline(self, *_args) -> str:
        return self._session._request_input()

    def read(self, *_args) -> str:
        return self._session._request_input()

    def isatty(self) -> bool:
        return False


def _describe_locals(frame: FrameType) -> list[tuple[str, ValueRepr]]:
    """A frame's variables, minus dunders (``__builtins__``, ``__spec__``,
    nobug's ``__nobug_record__``, ...) that are noise to a learner."""
    return [(name, describe(value)) for name, value in frame.f_locals.items()
            if not (name.startswith("__") and name.endswith("__"))]


class DebugSession:
    def __init__(
        self,
        path: str,
        argv: list[str] | None = None,
        instrument: bool = True,
        module: str | None = None,
    ) -> None:
        """Debug the script at *path*, or, given *module*, run *path* as that
        module the way ``python -m`` does (see :meth:`for_module`)."""
        self.path = os.path.abspath(path)
        self.argv = [self.path] + list(argv or [])
        self.instrument = instrument
        self.module = module
        # sys.path[0] for the run: python -m uses the cwd, a script its own folder.
        self._import_root = os.getcwd() if module else os.path.dirname(self.path)
        self.venv_root = find_venv(self.path)

        self.breakpoints = Breakpoints()
        self.watches = Watches()
        self.bridge = Bridge()

        package_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self._tracer = Tracer(
            self._on_pause, self.breakpoints, package_dir,
            on_return=self._on_return if instrument else None,
        )

        self._frames: list[FrameType] = []  # the paused stack, innermost first (UI evals against it)
        self._watch_changed: set[str] = set()  # watches whose value changed at this pause
        self._paused = False
        self._finished = False
        self._source_cache: dict[str, list[str]] = {}
        self._mtimes: dict[str, float | None] = {}  # per loaded file, for live reload
        self._thread: threading.Thread | None = None
        self._terminate = threading.Event()  # set by terminate() to unwind the run

        # For the post-run collapse: the previous pause location and the command
        # that resumed from it, so a step-over can resolve the line it just ran.
        self._prev_pause: tuple[FrameType, int] | None = None  # frame and line of the last pause
        self._last_resume: Command | None = None

        # Rendered values from the previous pause, to flag what changed.
        self._prev_locals: dict[tuple[str, str], dict[str, str]] = {}
        self._prev_watch: dict[str, str] = {}

        # stdout/stderr capture
        self._out_lock = threading.Lock()
        self._out_buffer: list[str] = []

        # stdin handshake
        self._input_event = threading.Event()
        self._want_input = False
        self._input_line: str | None = None

    @classmethod
    def for_module(
        cls, name: str, argv: list[str] | None = None, instrument: bool = True, search_path: list[str] | None = None
    ) -> "DebugSession":
        """A session for ``python -m name``. Raises ModuleTargetError if *name*
        can't be run that way."""
        path, module = find_module_file(name, search_path)
        return cls(path, argv, instrument=instrument, module=module)

    # -- lifecycle -------------------------------------------------------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="nobug-debuggee", daemon=True)
        self._thread.start()

    def terminate(self, timeout: float = 2.0) -> None:
        """Unwind the running debuggee thread and wait for it to exit.

        Used by in-app restart. Wakes the thread whether it's paused at a line
        (via a QUIT command) or blocked on stdin (via the input event), so its
        ``finally`` in ``_run`` runs and restores sys.stdout/argv before a fresh
        session installs its own, which keeps each restart from leaking a thread.
        """
        if self._finished or self._thread is None:
            return
        self._terminate.set()
        self.bridge.send(Command.QUIT)   # wake a thread blocked at a pause
        self._input_event.set()          # wake a thread blocked on input()
        self._thread.join(timeout)

    def _run(self) -> None:
        import sys

        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                source = fh.read()
            code, extra_globals = self._compile(source, self.path)
        except Exception as exc:
            self.bridge.finish(PauseState(event="finished", message=f"Could not load {self.path}: {exc}"))
            return

        # A real module registered as __main__, like runpy does, so pickle,
        # typing.get_type_hints, etc. can find the program's own classes.
        main = ModuleType("__main__")
        globs = main.__dict__
        globs.update({"__file__": self.path, "__builtins__": __builtins__, **extra_globals})
        if self.module:
            globs["__package__"] = self.module.rpartition(".")[0]
            globs["__spec__"] = importlib.util.spec_from_file_location(self.module, self.path)

        old_out, old_err, old_in = sys.stdout, sys.stderr, sys.stdin
        old_argv = sys.argv
        old_path = list(sys.path)
        old_meta_path = list(sys.meta_path)
        old_main = sys.modules.get("__main__")
        sys.stdout = _StreamProxy(self)      # type: ignore[assignment]
        sys.stderr = _StreamProxy(self)      # type: ignore[assignment]
        sys.stdin = _StdinProxy(self)        # type: ignore[assignment]
        sys.argv = list(self.argv)
        self._activate_venv()
        sys.path.insert(0, self._import_root)
        sys.modules["__main__"] = main
        if self.instrument:
            sys.meta_path.insert(0, InstrumentingFinder(self._tracer.is_user_file, self._compile))

        message = "Program finished."
        try:
            if globs.get("__package__"):
                # Like pdb -m: the parent package's __init__ runs before tracing,
                # so the first pause is in the module itself.
                importlib.import_module(globs["__package__"])
            self._tracer.start()
            exec(code, globs)
        except DebuggeeExit:
            message = "Program terminated."
        except SystemExit as exc:
            message = f"Program exited (code {exc.code})."
        except Exception as exc:
            message = self._post_mortem(exc)
        except BaseException:
            message = "Program raised an unhandled exception:\n" + traceback.format_exc()
        finally:
            self._tracer.stop()
            sys.stdout, sys.stderr, sys.stdin = old_out, old_err, old_in
            sys.argv = old_argv
            sys.path[:] = old_path
            sys.meta_path[:] = old_meta_path
            self._forget_user_modules()
            if old_main is not None:
                sys.modules["__main__"] = old_main
            self._finished = True
            self.bridge.finish(PauseState(event="finished", message=message))

    def _compile(self, source: str, path: str) -> tuple[CodeType, dict[str, object]]:
        """Compile a user file, instrumented when enabled, for the main script
        and the import hook alike. Returns the code and the globals it needs.

        Instrumentation rewrites the AST so sub-expressions report their real
        values as the program runs. If it trips over a construct we mishandle,
        fall back to the original code rather than fail the run.
        """
        if not self.instrument:
            return compile(source, path, "exec", dont_inherit=True), {}
        try:
            code, recorder = instrument_source(source, path, hook=self._tracer)
        except Exception as exc:
            code = compile(source, path, "exec", dont_inherit=True)  # a genuine syntax error surfaces here
            name = os.path.basename(path)
            self._emit_output(f"[nobug] expression instrumentation disabled for {name}: {exc}\n")
            return code, {}
        return code, recorder_globals(recorder)

    def _forget_user_modules(self) -> None:
        """Drop the program's own modules from ``sys.modules`` so the next run
        (a restart) imports them fresh from disk instead of reusing stale copies.
        Stdlib and third-party modules stay cached; re-importing those is slow
        and some compiled packages don't survive it."""
        import sys

        for name, module in list(sys.modules.items()):
            path = getattr(module, "__file__", None)
            if path and self._tracer.is_user_file(path):
                del sys.modules[name]

    def _activate_venv(self) -> None:
        """Put the detected venv's site-packages ahead of ours on sys.path so the
        debuggee's imports resolve against it. Restored in _run's finally."""
        if self.venv_root is None:
            return
        import site
        import sys

        dirs = site_packages(self.venv_root)
        if not dirs:
            return
        for d in dirs:
            site.addsitedir(d)        # process .pth (editable installs, namespace pkgs)
            if d in sys.path:
                sys.path.remove(d)
            sys.path.insert(0, d)     # venv wins over our own environment

        self._emit_output(f"[nobug] using virtualenv: {self.venv_root}\n")
        running = f"python{sys.version_info.major}.{sys.version_info.minor}"
        versioned = [d for d in dirs if f"{os.sep}python" in d]  # posix lib/pythonX.Y layout
        if versioned and not any(f"{os.sep}{running}{os.sep}" in d for d in versioned):
            self._emit_output(
                f"[nobug] warning: this venv was not built for the running {running}; "
                "compiled packages may fail to import\n"
            )

    # -- pause assembly (runs on the debuggee thread) -------------------
    def _on_pause(self, frame, event: str) -> Command:
        return self._pause(self._live_frames(frame), event)

    def _on_return(self, frame: FrameType) -> None:
        recorder = frame.f_globals.get(RECORDER_NAME)
        if recorder is not None:
            recorder.frame_returned(frame)

    def _post_mortem(self, exc: Exception) -> str:
        """Pause on the user frame that raised an unhandled exception, like pdb's
        post-mortem, so its stack and locals can be inspected before the program
        ends. Returns the final status message."""
        self._tracer.stop()  # inspecting the dead frames must not re-enter the tracer
        frames = self._traceback_frames(exc.__traceback__)
        tb = exc.__traceback__
        while tb is not None and not self._tracer.is_user_file(tb.tb_frame.f_code.co_filename):
            tb = tb.tb_next  # drop nobug's own exec() frame from the report
        report = "".join(traceback.format_exception(type(exc), exc, tb))
        if not frames or self._terminate.is_set():
            return "Program raised an unhandled exception:\n" + report
        self._pause(frames, "exception", "Unhandled exception (inspect, then c or q to end):\n" + report)
        return f"Program ended with {type(exc).__name__}: {exc}"

    def _pause(self, frames: list[tuple[FrameType, int]], event: str, message: str = "") -> Command:
        self._frames = [f for f, _ in frames]
        state = self._build_state(frames, event, message)
        self._paused = True
        command = self.bridge.pause(state)
        self._paused = False
        return command

    def _live_frames(self, frame: FrameType) -> list[tuple[FrameType, int]]:
        """``(frame, line)`` pairs from *frame* out to the program's bottom frame."""
        frames = []
        f = frame
        while f is not None:
            frames.append((f, f.f_lineno))
            if f is self._tracer.botframe:
                break
            f = f.f_back
        return frames

    def _traceback_frames(self, tb: TracebackType | None) -> list[tuple[FrameType, int]]:
        """User frames of a traceback, innermost first. A finished frame no longer
        links to its caller, so the traceback is the only record of the stack."""
        frames = []
        while tb is not None:
            if self._tracer.is_user_file(tb.tb_frame.f_code.co_filename):
                frames.append((tb.tb_frame, tb.tb_lineno))
            tb = tb.tb_next
        return frames[::-1]

    def _build_state(self, frames: list[tuple[FrameType, int]], event: str, message: str = "") -> PauseState:
        """Render a pause; *frames* is the stack as ``(frame, line)``, innermost first."""
        frame, line = frames[0]
        file = frame.f_code.co_filename
        line_text = self._source_line(file, line)

        stack = [FrameSnapshot(func=f.f_code.co_name, file=f.f_code.co_filename, line=f_line)
                 for f, f_line in frames]
        stack[0].locals = _describe_locals(frame)
        stack[0].changed = self._changed_locals(stack[0])
        for (f, _), snap in zip(frames, stack):
            view = self._tracer.views.get(f)
            if view is not None:
                snap.inline = render_inline(view, self.source_lines(snap.file))
        # Mid-expression, the line-ahead preview no longer describes what's next.
        stepping = stack[0].inline is not None

        watches = self.watches.evaluate(frame)
        self._mark_watch_changes(watches)

        ran_line_text, ran_steps = self._ran_collapse()
        self._prev_pause = (frame, line)

        return PauseState(
            event=event,
            file=file,
            line=line,
            func=frame.f_code.co_name,
            line_text=line_text,
            stack=stack,
            watches=watches,
            expr_steps=[] if stepping else self._expr_steps(line_text, line, frame),
            line_result=None if stepping or not line_text else resolve_line_result(line_text, frame),
            ran_line_text=ran_line_text,
            ran_steps=ran_steps,
            message=message,
        )

    def _changed_locals(self, snap: FrameSnapshot) -> set[str]:
        """Names in *snap* whose rendered value differs from this frame's last
        pause. Keyed per (file, func) so returning to a function compares against
        the last time we were in it; the first visit highlights nothing.
        """
        key = (snap.file, snap.func)
        current = {name: vr.text for name, vr in snap.locals}
        previous = self._prev_locals.get(key)
        self._prev_locals[key] = current
        if previous is None:
            return set()
        return {name for name, text in current.items() if previous.get(name) != text}

    def _mark_watch_changes(self, watches: list[WatchValue]) -> None:
        self._watch_changed = set()
        for w in watches:
            text = w.value.text if w.value is not None else (w.error or "")
            if w.expr in self._prev_watch and self._prev_watch[w.expr] != text:
                w.changed = True
                self._watch_changed.add(w.expr)
            self._prev_watch[w.expr] = text

    def _ran_collapse(self):
        """The line a step-over just executed, resolved with real values.

        The recorder captures values while a line runs, so right after stepping
        over a line its entries are current. We surface the full collapse only
        when that line held a call (or some other expression the live prediction
        can't show); otherwise the predictions already covered it.
        """
        if self._last_resume != Command.STEP_OVER or self._prev_pause is None:
            return "", []
        frame, line = self._prev_pause
        file = frame.f_code.co_filename
        recorder = frame.f_globals.get(RECORDER_NAME)
        if recorder is None:
            return "", []
        ran_steps = recorder.steps_for_line(line, frame)
        if not any(s.opaque for s in ran_steps):
            return "", []
        return self._source_line(file, line), ran_steps

    def _expr_steps(self, line_text: str, line: int, frame):
        """Sub-expressions of the line about to run, evaluated live.

        We pause before a line runs, so the recorder's captures for this line
        are stale: they come from its previous execution (a prior loop
        iteration). Only the live prediction reflects the line about to run, so
        the per-step panel uses it alone. Recorded call results, which exist
        only after the line runs, surface in the post-execution view instead.
        """
        if not line_text:
            return []
        return resolve_line(line_text, frame)

    def _source_line(self, file: str, line: int) -> str:
        lines = self.source_lines(file)
        if 1 <= line <= len(lines):
            return lines[line - 1].rstrip("\n")
        return ""

    def source_lines(self, file: str) -> list[str]:
        key = normalize(file)
        if key not in self._source_cache:
            try:
                with open(key, "r", encoding="utf-8") as fh:
                    self._source_cache[key] = fh.readlines()
            except Exception:
                self._source_cache[key] = []
            self._mtimes[key] = self._mtime(key)
        return self._source_cache[key]

    @staticmethod
    def _mtime(path: str) -> float | None:
        try:
            return os.path.getmtime(path)
        except OSError:
            return None

    def reload_changed(self) -> list[str]:
        """Re-read any loaded source file whose mtime advanced. Returns the
        changed files (normalized). The running program keeps executing the code
        it already loaded; only the displayed source changes."""
        changed: list[str] = []
        for key in list(self._source_cache):
            mtime = self._mtime(key)
            if mtime is None or mtime == self._mtimes.get(key):
                continue
            self._source_cache.pop(key, None)
            self.source_lines(key)  # re-reads and refreshes the mtime
            changed.append(key)
        return changed

    # -- resume commands (UI thread) ------------------------------------
    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def finished(self) -> bool:
        return self._finished

    def poll_state(self) -> PauseState | None:
        return self.bridge.poll()

    def step_into(self) -> None:
        if self._paused:
            self._last_resume = Command.STEP_INTO
            self.bridge.send(Command.STEP_INTO)

    def step_over(self) -> None:
        if self._paused:
            self._last_resume = Command.STEP_OVER
            self.bridge.send(Command.STEP_OVER)

    def step_out(self) -> None:
        if self._paused:
            self._last_resume = Command.STEP_OUT
            self.bridge.send(Command.STEP_OUT)

    def cont(self) -> None:
        if self._paused:
            self._last_resume = Command.CONTINUE
            self.bridge.send(Command.CONTINUE)

    def expr_into(self) -> None:
        """Thonny's step into (F7): the next expression step, entering calls."""
        if self._paused:
            self._last_resume = Command.EXPR_INTO
            self.bridge.send(Command.EXPR_INTO)

    def expr_over(self) -> None:
        """Thonny's step over (F6): finish the focused piece and show its value."""
        if self._paused:
            self._last_resume = Command.EXPR_OVER
            self.bridge.send(Command.EXPR_OVER)

    def run_to(self, file: str, line: int) -> None:
        if self._paused:
            self._last_resume = Command.CONTINUE
            self._tracer.temp_stop = (normalize(file), line)
            self.bridge.send(Command.CONTINUE)

    def interrupt(self) -> bool:
        """Ask the running program to pause at its next line of user code.
        Returns False if it isn't running."""
        if self._paused or self._finished or self._thread is None:
            return False
        self._tracer.interrupt_requested = True
        return True

    def quit(self) -> None:
        if self._paused:
            self.bridge.send(Command.QUIT)

    # -- breakpoints / watches (thin pass-throughs) ---------------------
    def toggle_breakpoint(self, file: str, line: int, condition: str | None = None) -> Breakpoint | None:
        return self.breakpoints.toggle(file, line, condition)

    def add_watch(self, expr: str) -> None:
        self.watches.add(expr)

    def remove_watch(self, expr: str) -> None:
        self.watches.remove(expr)

    def _selected_frame(self, frame_index: int) -> FrameType | None:
        # Only while paused: a running program's frames are changing under us.
        if not self._paused or not 0 <= frame_index < len(self._frames):
            return None
        return self._frames[frame_index]

    def evaluate(self, expr: str, frame_index: int = 0) -> str:
        """One-off eval (``:print``) in a frame of the paused stack, 0 being
        the innermost, like pdb after ``u``/``d``. UI thread."""
        frame = self._selected_frame(frame_index)
        if frame is None:
            return "<not paused>"
        try:
            value = eval(expr, frame.f_globals, frame.f_locals)
        except Exception as exc:
            return f"{exc.__class__.__name__}: {exc}"
        return describe(value).text

    def frame_locals(self, frame_index: int) -> list[tuple[str, ValueRepr]] | None:
        """Describe an outer frame's variables on demand. UI thread."""
        frame = self._selected_frame(frame_index)
        return None if frame is None else _describe_locals(frame)

    def watch_values(self, frame_index: int = 0) -> list[WatchValue]:
        """Re-evaluate the watches in a frame of the paused stack, for when the
        user changes frame or the watch list. Changes are only marked in the
        innermost frame, where they come from stepping. UI thread."""
        frame = self._selected_frame(frame_index)
        if frame is None:
            return []
        watches = self.watches.evaluate(frame)
        if frame_index == 0:
            for w in watches:
                w.changed = w.expr in self._watch_changed
        return watches

    # -- stdout/stderr capture ------------------------------------------
    def _emit_output(self, text: str) -> None:
        with self._out_lock:
            self._out_buffer.append(text)

    def drain_output(self) -> str:
        with self._out_lock:
            if not self._out_buffer:
                return ""
            text = "".join(self._out_buffer)
            self._out_buffer.clear()
        return text

    # -- stdin handshake -------------------------------------------------
    def _request_input(self) -> str:
        self._input_line = None
        self._input_event.clear()
        self._want_input = True
        self._input_event.wait()
        self._want_input = False
        if self._terminate.is_set():
            raise DebuggeeExit
        line = self._input_line if self._input_line is not None else ""
        self._input_line = None
        return line

    def wants_input(self) -> bool:
        return self._want_input

    def provide_input(self, text: str) -> None:
        self._input_line = text if text.endswith("\n") else text + "\n"
        self._input_event.set()
