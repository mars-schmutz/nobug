"""The stepping core, built on ``sys.settrace``.

settrace works on every supported CPython (3.9+) and on Linux and macOS alike.
Moving to ``sys.monitoring`` (3.12+) would cut overhead, and it could hide
behind this same class, but it isn't done yet.

Stepping is expressed in terms of frame depth, measured by walking ``f_back``
to the bottom frame. That keeps the logic independent of which frames we trace:

* step into: stop at the next user line anywhere
* step over: stop at the next user line at this depth or shallower
* step out:  stop at the next user line strictly shallower than this one
* continue:  stop only at a breakpoint (or a one-shot "run to" target)

When a step leaves the frame it started in, the caller is often mid-line (``print(f())``
or ``return n * fact(n - 1)``) and won't produce another line event, so the step
would run on past it. Instead the caller is switched to per-opcode events and we
stop on its first instruction after the return, the way pdb and gdb land back in
the caller.

Expression stepping (``e``/``E``, Thonny's F7/F6) runs on events from the
instrumented program (see ``exprstep.instrument``) rather than trace events:
:meth:`Tracer.expr_event` receives every "before"/"after" of a sub-expression
while it's active, and line events count as "a statement is about to run".
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable

from .breakpoints import Breakpoints, normalize
from .commands import Command
from .exprstep.instrument import RECORDER_NAME, set_stepping
from .exprstep.live import ExprView, _contains

EXPR_MODES = (Command.EXPR_INTO, Command.EXPR_OVER)


class DebuggeeExit(BaseException):
    """Raised inside the debuggee to unwind it on QUIT.

    A ``BaseException`` rather than ``Exception``, so the target program's own
    ``except Exception`` handlers can't swallow the teardown. ``KeyboardInterrupt``
    and ``SystemExit`` pass through for the same reason.
    """


def _prefix_dirs() -> tuple[str, ...]:
    seen = []
    for base in (sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix):
        rp = os.path.realpath(base)
        if rp not in seen:
            seen.append(rp)
    return tuple(seen)


class Tracer:
    """Drives ``sys.settrace`` for a single (single-threaded) debuggee."""

    def __init__(
        self,
        on_pause: Callable,  # (frame, event) -> Command
        breakpoints: Breakpoints,
        package_dir: str,
        on_return: Callable | None = None,  # (frame) -> None, as a user frame exits
    ) -> None:
        self.on_pause = on_pause
        self.on_return = on_return
        self.breakpoints = breakpoints
        self._prefixes = _prefix_dirs()
        self._package_dir = os.path.realpath(package_dir)
        self._user_files: dict[str, bool] = {}  # co_filename -> is_user_file

        self.mode = Command.STEP_INTO  # stop on the first user line
        self.cmd_depth = 0
        self.cmd_frame = None   # the frame the last step command was issued in
        self._return_target = None  # caller to stop in once cmd_frame returns
        self.botframe = None
        self.temp_stop: tuple[str, int] | None = None  # one-shot "run to"
        self._computing = False  # re-entrancy guard while building a PauseState
        # Set from the UI thread to stop at the next user line, whatever the mode.
        self.interrupt_requested = False

        # Expression stepping. Read on every instrumented sub-expression, so a
        # plain attribute rather than a mode comparison.
        self.expr_active = False
        self.views: dict = {}  # frame -> ExprView, while expression stepping
        self.cmd_focus: tuple[str, tuple] | None = None  # (event, span) a command was issued at
        self._last_event_frame = None

    # -- lifecycle -------------------------------------------------------
    def start(self) -> None:
        sys.settrace(self._global_trace)

    def stop(self) -> None:
        sys.settrace(None)

    # -- file classification --------------------------------------------
    def is_user_file(self, path: str) -> bool:
        """User code = not stdlib, not site-packages, not nobug itself.

        Memoized: this runs on every call event, including each call into the
        expression recorder.
        """
        cached = self._user_files.get(path)
        if cached is None:
            cached = self._user_files[path] = self._classify(path)
        return cached

    def _classify(self, path: str) -> bool:
        if not path or path.startswith("<"):
            return False
        rp = normalize(path)
        if rp.startswith(self._package_dir):
            return False
        # Installed packages, including ones from the program's own virtualenv,
        # which lives outside nobug's interpreter prefixes.
        if any(part in ("site-packages", "dist-packages") for part in rp.split(os.sep)):
            return False
        return not any(rp.startswith(p) for p in self._prefixes)

    # -- depth -----------------------------------------------------------
    def _depth(self, frame) -> int:
        depth = 0
        f = frame
        while f is not None:
            depth += 1
            if f is self.botframe:
                break
            f = f.f_back
        return depth

    # -- trace callbacks -------------------------------------------------
    def _global_trace(self, frame, event, arg):
        if self._computing:
            return None
        if event != "call":
            return None
        if not self.is_user_file(frame.f_code.co_filename):
            # Don't trace into stdlib/3rd-party frames; we still see them as
            # depth when user code calls back out, via _depth's f_back walk.
            return None
        if self.botframe is None:
            self.botframe = frame
        return self._local_trace

    def _local_trace(self, frame, event, arg):
        if self._computing:
            return self._local_trace
        if event == "line":
            if self.expr_active:
                self._expr_line(frame)
            else:
                self._maybe_stop(frame)
        elif event == "opcode":
            # Exception-handling instructions belong to no line; wait for one that does.
            if frame is self._return_target and frame.f_lineno is not None:
                self._pause(frame, at_line=False)
        elif event == "return":
            if frame is self.cmd_frame and self.mode != Command.CONTINUE:
                # Stepping through expressions, an instrumented caller reports
                # the call's value next, which is where Thonny stops.
                if not (self.expr_active and self._caller_instrumented(frame)):
                    self._stop_in_caller(frame)
            if self.views:
                self.views.pop(frame, None)
            if self.on_return is not None:
                self.on_return(frame)
        return self._local_trace

    @staticmethod
    def _traced_caller(frame):
        caller = frame.f_back
        while caller is not None and caller.f_trace is None:
            caller = caller.f_back
        return caller

    def _caller_instrumented(self, frame) -> bool:
        caller = self._traced_caller(frame)
        return caller is not None and RECORDER_NAME in caller.f_globals

    def _stop_in_caller(self, frame) -> None:
        """Arrange to stop as soon as control is back in the nearest traced
        caller (stdlib frames in between, like ``sorted`` calling a key, aren't
        traced and are skipped)."""
        caller = self._traced_caller(frame)
        if caller is None:
            return  # the program itself is ending
        caller.f_trace_opcodes = True
        self._return_target = caller

    def _clear_return_target(self) -> None:
        if self._return_target is not None:
            self._return_target.f_trace_opcodes = False
            self._return_target = None

    def _forced_stop(self, frame, file: str, line: int) -> bool:
        """Stops that apply whatever the command: interrupt, run-to, breakpoints."""
        if self.interrupt_requested:
            return True
        if self.temp_stop is not None and normalize(file) == self.temp_stop[0] and line == self.temp_stop[1]:
            self.temp_stop = None
            return True
        return self.breakpoints.hits(file, line, frame)

    def _should_stop(self, frame, file: str, line: int) -> bool:
        if self._forced_stop(frame, file, line):
            return True
        if self.mode == Command.STEP_INTO:
            return True
        if self.mode == Command.STEP_OVER:
            return self._depth(frame) <= self.cmd_depth
        if self.mode == Command.STEP_OUT:
            return self._depth(frame) < self.cmd_depth
        return False  # CONTINUE

    def _maybe_stop(self, frame) -> None:
        if self._should_stop(frame, frame.f_code.co_filename, frame.f_lineno):
            self._pause(frame)

    # -- expression stepping ---------------------------------------------
    def _expr_line(self, frame) -> None:
        """A line event while stepping through expressions: the start of a
        statement, Thonny's "before_statement"."""
        recorder = frame.f_globals.get(RECORDER_NAME)
        stmt = recorder.stmt_at_line.get(frame.f_lineno) if recorder is not None else None
        if self._forced_stop(frame, frame.f_code.co_filename, frame.f_lineno):
            stop = True
        elif stmt is not None:
            stop = self._expr_should_stop(frame, "statement", recorder.nodes[stmt])
        else:
            stop = recorder is None and self.mode == Command.EXPR_INTO  # uninstrumented: step by line
        if stmt is not None and (stop or frame is self.cmd_frame):
            self.views[frame] = ExprView(recorder, stmt)
            self._last_event_frame = frame
        if stop:
            self._pause(frame)

    def expr_event(self, frame, recorder, node_id: int, is_after: bool, value: object) -> None:
        """Called by the instrumented program before and after each sub-expression."""
        if self._computing:
            return
        node = recorder.nodes[node_id]
        if node.stops:
            event = "after" if is_after else "before"
            shown = not (is_after and node.skip_after)
            if self._expr_progress(frame, recorder, event, node_id, value, shown):
                self._pause(frame)
        if not (is_after and node.again is not None and self.expr_active):
            return
        parent, kind = node.again
        self._computing = True  # truthiness can run a user __bool__
        try:
            again = kind == "last" or (kind == "or") == bool(value)
        except Exception:
            again = False
        finally:
            self._computing = False
        if again and self._expr_progress(frame, recorder, "again", parent, None, True):
            self._pause(frame)

    def _expr_progress(self, frame, recorder, event, node_id, value, shown) -> bool:
        """Record an event in the frame's view; whether to stop there."""
        if self.mode == Command.EXPR_OVER and frame is not self.cmd_frame and self._alive(self.cmd_frame, frame):
            return False  # inside a call being stepped over: nothing here will be shown
        view = self.views.get(frame)
        if view is None or view.recorder is not recorder:
            view = self.views[frame] = ExprView(recorder, None)
        view.update(event, node_id, value, frame_changed=frame is not self._last_event_frame)
        self._last_event_frame = frame
        return shown and (self.interrupt_requested or self._expr_should_stop(frame, event, recorder.nodes[node_id]))

    def _expr_should_stop(self, frame, event: str, node) -> bool:
        if self.mode == Command.EXPR_INTO:
            return True
        # EXPR_OVER: Thonny's step-over, except that it also stops on the focused
        # piece's own result, so a call shows its value before moving on.
        if frame is not self.cmd_frame:
            return not self._alive(self.cmd_frame, frame)  # keep going inside calls
        cmd_event, cmd_span = self.cmd_focus
        if cmd_event == "after":
            return True
        if not _contains(cmd_span, node.span):
            return True
        if node.span == cmd_span:
            return event == "after" or (event == "again" and node.is_stmt and cmd_event == "statement")
        return False

    @staticmethod
    def _alive(target, frame) -> bool:
        while frame is not None:
            if frame is target:
                return True
            frame = frame.f_back
        return False

    def _reset_view(self, frame, at_line: bool) -> None:
        """A pause outside expression stepping starts the frame's view afresh."""
        recorder = frame.f_globals.get(RECORDER_NAME)
        stmt = recorder.stmt_at_line.get(frame.f_lineno) if at_line and recorder is not None else None
        if stmt is None:
            self.views.pop(frame, None)
        else:
            self.views[frame] = ExprView(recorder, stmt)

    def _pause(self, frame, at_line: bool = True) -> None:
        self._clear_return_target()
        if not self.expr_active:
            self._reset_view(frame, at_line)

        # Build the PauseState and block for the user's command with tracing
        # suppressed, so evaluating watches / reprs / sub-expressions (which may
        # run user __repr__ code) cannot re-enter the tracer.
        self._computing = True
        try:
            command = self.on_pause(frame, "line")
        finally:
            self._computing = False
            # Already paused, so a request made meanwhile has been answered.
            self.interrupt_requested = False

        if command == Command.QUIT:
            # Unwind the debuggee's stack so the thread ends cleanly: its
            # finally in DebugSession._run restores sys.stdout/argv. This serves
            # both app-quit and in-app restart.
            raise DebuggeeExit
        self.mode = command
        self.cmd_depth = self._depth(frame)
        self.cmd_frame = frame
        view = self.views.get(frame)
        self.cmd_focus = (view.event, view.focus_span) if view is not None and view.focus is not None else None
        if command == Command.EXPR_OVER and self.cmd_focus is None:
            self.mode = Command.STEP_OVER  # nothing instrumented to step through
        was_active, self.expr_active = self.expr_active, self.mode in EXPR_MODES
        if self.expr_active != was_active:
            set_stepping(self.expr_active)
        if not self.expr_active:
            # Other commands don't follow expressions, so the views would go stale.
            self.views.clear()
        self._last_event_frame = frame
