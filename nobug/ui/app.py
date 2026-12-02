"""The nobug Textual application."""

from __future__ import annotations

import os

from textual import events
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Input, RichLog, Static

from ..engine.breakpoints import Breakpoint, normalize, parse_location
from ..engine.session import DebugSession
from ..engine.state import InlineView, PauseState, WatchValue
from . import keys
from .widgets import (
    InfoPanel,
    SourceView,
    format_expr,
    format_inline,
    format_locals,
    format_stack,
    format_watches,
    shift_size,
    substitute_inline,
)

# Cells a panel grows/shrinks per keyboard resize keystroke.
RESIZE_STEP = 2


class NobugApp(App):
    CSS = """
    Screen { layout: vertical; }
    #status { height: 1; background: $primary; color: $text; padding: 0 1; }
    #main { height: 1fr; }
    #left { width: 2fr; }
    #right { width: 3fr; }
    #source { height: 1fr; }
    /* Clamped %: shrinks with the terminal, capped so big screens keep today's feel. */
    #expr { height: 30%; min-height: 5; max-height: 14; }
    #watch { height: 1fr; }
    #stack { height: 1fr; }
    #console { height: 18%; min-height: 3; max-height: 8; padding: 0 1; }
    #cmd { dock: bottom; display: none; border: round $accent; }
    .panel { border: round $panel-lighten-2; border-title-color: $text-muted; border-title-style: bold; }
    .panel:focus-within { border-title-color: $text; }
    .panel:focus { border: round $accent; }

    /* When zoomed in (few cells), give the scarce space to source + expression. */
    Screen.-short #expr { height: 25%; min-height: 4; }
    Screen.-short #console { height: 14%; min-height: 3; }
    Screen.-narrow #left { width: 1fr; }
    Screen.-narrow #right { width: 2fr; }
    """

    # Textual applies the matching class to the Screen on resize.
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (100, "-wide")]
    VERTICAL_BREAKPOINTS = [(0, "-short"), (30, "-tall")]

    def __init__(self, session: DebugSession) -> None:
        super().__init__()
        self.session = session
        self.state: PauseState | None = None
        self.running = True
        self.frame_index = 0
        self._watches: list[WatchValue] = []  # as evaluated in the selected frame
        self._inline_step = 0

        self._pending: str | None = None      # 'g' or 'ctrl+w'
        self._input_mode: str | None = None    # 'command' | 'search' | 'stdin'
        self._search_term = ""
        self._matches: list[int] = []
        self._match_idx = 0

    # -- layout ----------------------------------------------------------
    def compose(self) -> ComposeResult:
        yield Static("", id="status", markup=False)  # "[Paused]" isn't a style tag
        with Horizontal(id="main"):
            with Vertical(id="left"):
                yield InfoPanel("Stack / Locals", id="stack", classes="panel")
                yield InfoPanel("Watches", id="watch", classes="panel")
            with Vertical(id="right"):
                yield SourceView(id="source", classes="panel")
                yield InfoPanel("Expression", id="expr", classes="panel")
        yield RichLog(id="console", classes="panel", highlight=False, markup=False, wrap=True)
        yield Input(id="cmd")

    def on_mount(self) -> None:
        self.source.border_title = "Source"
        self.out.border_title = "Console"
        lines = self.session.source_lines(self.session.path)
        self.source.load(self.session.path, lines)
        self._focus_order = [self.source, self.expr, self.stack, self.watch, self.out]
        self.session.start()
        self.set_interval(0.03, self._tick)
        self.set_interval(0.5, self._check_reload)  # live reload: pick up edits on disk
        self.source.focus()
        self._set_status("Running…")

    # -- handy lookups ---------------------------------------------------
    @property
    def source(self) -> SourceView:
        return self.query_one("#source", SourceView)

    @property
    def expr(self) -> InfoPanel:
        return self.query_one("#expr", InfoPanel)

    @property
    def watch(self) -> InfoPanel:
        return self.query_one("#watch", InfoPanel)

    @property
    def stack(self) -> InfoPanel:
        return self.query_one("#stack", InfoPanel)

    @property
    def out(self) -> RichLog:
        return self.query_one("#console", RichLog)

    @property
    def main(self) -> Horizontal:
        return self.query_one("#main", Horizontal)

    @property
    def left(self) -> Vertical:
        return self.query_one("#left", Vertical)

    @property
    def right(self) -> Vertical:
        return self.query_one("#right", Vertical)

    @property
    def cmd(self) -> Input:
        return self.query_one("#cmd", Input)

    # -- the poll loop ---------------------------------------------------
    def _tick(self) -> None:
        output = self.session.drain_output()
        if output:
            self.out.write(output.rstrip("\n"))

        state = self.session.poll_state()
        if state is not None:
            self._apply_state(state)

        if self.running and self.session.wants_input() and self._input_mode is None:
            self._open_input("stdin", "stdin> ", "")

    def _check_reload(self) -> None:
        """Re-read source files edited on disk (see ``session.reload_changed``)."""
        changed = self.session.reload_changed()
        if not changed:
            return
        if self.source.file and normalize(self.source.file) in changed:
            self.source.load(self.source.file, self.session.source_lines(self.source.file))
            self._refresh_gutter()
        self.out.write("reloaded " + ", ".join(f.rsplit("/", 1)[-1] for f in changed))

    def _apply_state(self, state: PauseState) -> None:
        if state.event == "finished":
            self.running = False
            self.state = None
            self.source.set_current(None)
            if state.message:
                self.out.write(state.message)
            self._set_status(state.message.splitlines()[0] if state.message else "Finished")
            return

        self.state = state
        self.frame_index = 0
        self._watches = state.watches
        self._inline_step = 0
        self.source.clear_inline()
        if state.file != self.source.file:
            self.source.load(state.file, self.session.source_lines(state.file))
        self._refresh_gutter()
        self.source.set_current(state.line)
        self._set_next_eval()
        self._show_frame_inline()
        self._render_panels()
        if state.event == "exception":
            self.out.write(state.message)
            self._set_status("Crashed: inspect, then c/q")
        else:
            self._set_status(self._pause_status())

    def _selected_inline(self) -> InlineView | None:
        if self.state is None or not self.state.stack:
            return None
        return self.state.stack[self.frame_index].inline

    def _show_frame_inline(self) -> None:
        """Draw the selected frame's expression stepping over its line."""
        view = self._selected_inline()
        if view is None:
            self.source.clear_inline()
            return
        kind = {"before": "next", "after": "result"}.get(view.kind)
        self.source.set_inline(view.line, view.text, view.highlight, kind, view.done)

    def _pause_status(self) -> str:
        view = self._selected_inline()
        if view is None:
            return "Paused"
        return "evaluated" if view.kind == "after" else "about to evaluate"

    def _render_expr(self) -> None:
        """Render the expression panel, pointing ▶ at the step ``e`` resolves
        next. Tracking shows only on the executing line (frame 0, same file),
        matching the source view's next-eval marker."""
        state = self.state
        if state is None:
            return
        view = self._selected_inline()
        if view is not None:
            self.expr.set_content(format_inline(view))
            return
        on_exec_line = self.frame_index == 0 and self.source.file == state.file
        self.expr.set_content(
            format_expr(
                state.line_text,
                state.expr_steps,
                state.line_result,
                state.ran_line_text,
                state.ran_steps,
                active=self._inline_step if on_exec_line else -1,
            )
        )

    def _render_panels(self) -> None:
        state = self.state
        if state is None:
            return
        frame = state.stack[self.frame_index] if state.stack else None
        if frame is not None and frame.locals is None:
            frame.locals = self.session.frame_locals(self.frame_index) or []
        self._render_expr()
        self.watch.set_content(format_watches(self._watches))
        stack_text = format_stack(state.stack, self.frame_index)
        stack_text.append("\nlocals:\n", style="bold")
        stack_text.append(format_locals(frame.locals if frame else [], frame.changed if frame else frozenset()))
        self.stack.set_content(stack_text)

    def _set_next_eval(self) -> None:
        """Mark what ``e`` resolves first; only on the executing frame's line."""
        state = self.state
        if (state is not None and self.frame_index == 0 and state.expr_steps
                and not self.session.instrument and self.source.file == state.file):
            first = state.expr_steps[0]
            self.source.set_next_eval((first.col, first.end_col))
        else:
            self.source.set_next_eval(None)

    def _set_status(self, mode: str) -> None:
        if self.state is not None:
            loc = f"{self.state.file.rsplit('/', 1)[-1]}:{self.state.line} {self.state.func}()"
        else:
            loc = self.session.path.rsplit("/", 1)[-1]
        hint = ("s:into n:over r:out c:cont b:bp e/E:evaluate z:zoom  :cmd  ?:help q:quit"
                if self.size.width >= 100 else "s n r c b e  z:zoom  ?:help q:quit")
        self.query_one("#status", Static).update(f" {loc}   [{mode}]   {hint}")

    # -- key handling ----------------------------------------------------
    def on_key(self, event: events.Key) -> None:
        if self._input_mode is not None:
            if event.key == "escape":
                self._close_input()
                event.stop()
            return  # let the Input widget handle everything else

        token = event.character if (event.character and event.character.isprintable()
                                    and not event.character.isspace()) else event.key

        if self._pending == keys.PREFIX_GG:
            self._pending = None
            if token == "g":
                self.source.goto(1)
                event.stop()
            return
        if self._pending == keys.PREFIX_WINDOW:
            self._pending = None
            if token in ("h", "k"):
                self._cycle_focus(-1)
            elif token in ("l", "j"):
                self._cycle_focus(1)
            event.stop()
            return

        if token == keys.PREFIX_GG:
            self._pending = keys.PREFIX_GG
            event.stop()
            return
        if event.key == keys.PREFIX_WINDOW:
            self._pending = keys.PREFIX_WINDOW
            event.stop()
            return
        if token == keys.ENTER_COMMAND:
            self._open_input("command", ":", "")
            event.stop()
            return
        if token == keys.ENTER_SEARCH:
            self._open_input("search", "/", "")
            event.stop()
            return

        action = keys.DEBUG_KEYS.get(token) or keys.NAV_KEYS.get(token) or keys.NAV_KEYS.get(event.key)
        if action and hasattr(self, f"_act_{action}"):
            getattr(self, f"_act_{action}")()
            event.stop()

    # -- actions: debug control -----------------------------------------
    def _resume(self, command) -> None:
        if self.session.paused:
            command()
            self._set_status("Running…")

    def _act_step_into(self) -> None:
        self._resume(self.session.step_into)

    def _act_step_over(self) -> None:
        self._resume(self.session.step_over)

    def _act_step_out(self) -> None:
        self._resume(self.session.step_out)

    def _act_continue_(self) -> None:
        self._resume(self.session.cont)

    def _act_interrupt(self) -> None:
        if self.session.interrupt():
            self._set_status("Pausing…")

    def _act_quit(self) -> None:
        self.session.quit()
        self.exit()

    def _act_toggle_breakpoint(self) -> None:
        if not self.source.file:
            return
        line = self.source.cursor_line
        bp = self.session.toggle_breakpoint(self.source.file, line)
        self._refresh_gutter()
        self.out.write(self._bp_text("Breakpoint", bp) if bp else f"Cleared breakpoint at {self._short_path(self.source.file)}:{line}")

    def _act_print_expr(self) -> None:
        self._open_input("command", ":", "print ")

    def _act_pin_expr(self) -> None:
        self._open_input("command", ":", "display ")

    def _act_expr_into(self) -> None:
        if self.session.instrument:
            self._resume(self.session.expr_into)
        else:
            self._act_eval_inline()  # nothing reports as it runs: preview instead

    def _act_expr_over(self) -> None:
        self._resume(self.session.expr_over if self.session.instrument else self.session.step_over)

    def _act_eval_inline(self) -> None:
        """Resolve the current line in-line, one sub-expression per press.

        One press past the last step reverts the overlay to the raw line and
        steps over to the next line, like ``n``.
        """
        if not (self.running and self.state is not None and self.state.event == "line"):
            return
        steps = self.state.expr_steps
        if not steps:
            self.out.write("nothing to resolve in-line on this line")
            return
        if self._inline_step >= len(steps):
            self.session.step_over()
            return
        self._inline_step += 1
        self._update_inline()

    def _update_inline(self) -> None:
        state = self.state
        self._render_expr()  # advance the panel's ▶ pointer in step with the overlay
        if self._inline_step == 0 or state is None or self.source.file != state.file:
            self.source.clear_inline()
            if state is not None:
                self._set_status("Paused")
            return
        text, highlight, kind, done = substitute_inline(state.line_text, state.expr_steps, self._inline_step)
        self.source.set_inline(state.line, text, highlight, kind, done)
        self._set_status(f"inline {self._inline_step}/{len(state.expr_steps)}")

    def _act_frame_up(self) -> None:
        if self.state and self.frame_index < len(self.state.stack) - 1:
            self.frame_index += 1
            self._goto_frame()

    def _act_frame_down(self) -> None:
        if self.state and self.frame_index > 0:
            self.frame_index -= 1
            self._goto_frame()

    def _goto_frame(self) -> None:
        self._inline_step = 0
        frame = self.state.stack[self.frame_index]
        if frame.file != self.source.file:
            self.source.load(frame.file, self.session.source_lines(frame.file))
            self._refresh_gutter()
        self.source.goto(frame.line)
        self._set_next_eval()
        self._show_frame_inline()
        self._refresh_watches()
        self._set_status(self._pause_status())

    def _refresh_watches(self) -> None:
        """Re-evaluate the watches in the selected frame and redraw."""
        if self.state is not None:
            self._watches = self.session.watch_values(self.frame_index)
            self._render_panels()

    def _act_help(self) -> None:
        self.out.write(keys.HELP_TEXT)

    def _act_zoom_panel(self) -> None:
        """tmux-style zoom: blow the focused panel up full-screen, or restore."""
        if self.screen.maximized is not None:
            self.screen.minimize()
        elif self.focused is not None:
            self.screen.maximize(self.focused)

    # -- actions: navigation --------------------------------------------
    def _act_cursor_down(self) -> None:
        if self.focused is self.source:
            self.source.move_cursor(1)
        else:
            self._scroll_focused(1)

    def _act_cursor_up(self) -> None:
        if self.focused is self.source:
            self.source.move_cursor(-1)
        else:
            self._scroll_focused(-1)

    def _act_collapse(self) -> None:
        self._scroll_focused_x(-2)

    def _act_expand(self) -> None:
        self._scroll_focused_x(2)

    def _act_goto_bottom(self) -> None:
        if self.focused is self.source:
            self.source.goto(len(self.source.lines))

    def _act_half_down(self) -> None:
        self._scroll_focused(self._half_page())

    def _act_half_up(self) -> None:
        self._scroll_focused(-self._half_page())

    def _act_search_next(self) -> None:
        self._step_match(1)

    def _act_search_prev(self) -> None:
        self._step_match(-1)

    # -- actions: panel resize ------------------------------------------
    def _act_grow_height(self) -> None:
        self._resize("y", RESIZE_STEP)

    def _act_shrink_height(self) -> None:
        self._resize("y", -RESIZE_STEP)

    def _act_grow_width(self) -> None:
        self._resize("x", RESIZE_STEP)

    def _act_shrink_width(self) -> None:
        self._resize("x", -RESIZE_STEP)

    def _resize(self, dim: str, amount: int) -> None:
        pair = self._resize_pair(dim)
        if pair is not None:
            shift_size(pair[0], pair[1], dim, amount)

    def _resize_pair(self, dim: str) -> tuple | None:
        """The (focused-side, neighbour) widgets the focused panel resizes
        against along *dim*, or None when nothing resizes that way."""
        f = self.focused
        if dim == "x":  # width is on the columns, not the panels inside them
            if f in (self.stack, self.watch):
                return self.left, self.right
            if f in (self.source, self.expr):
                return self.right, self.left
            return None  # console spans the full width
        pairs = {
            self.stack: (self.stack, self.watch),
            self.watch: (self.watch, self.stack),
            self.source: (self.source, self.expr),
            self.expr: (self.expr, self.source),
            self.out: (self.out, self.main),
        }
        return pairs.get(f)

    def _half_page(self) -> int:
        return max(1, (self.focused.size.height if self.focused else 10) // 2)

    def _scroll_focused(self, delta: int) -> None:
        target = self.focused
        if target is self.source:
            self.source.move_cursor(delta)
        elif hasattr(target, "scroll_relative"):
            target.scroll_relative(y=delta, animate=False)

    def _scroll_focused_x(self, delta: int) -> None:
        if self.focused and hasattr(self.focused, "scroll_relative"):
            self.focused.scroll_relative(x=delta, animate=False)

    def _cycle_focus(self, direction: int) -> None:
        order = self._focus_order
        try:
            idx = order.index(self.focused)
        except ValueError:
            idx = 0
        order[(idx + direction) % len(order)].focus()

    # -- search ----------------------------------------------------------
    def _do_search(self, term: str) -> None:
        self._search_term = term
        self._matches = [i + 1 for i, line in enumerate(self.source.lines) if term in line]
        if not self._matches:
            self.out.write(f"no match for {term!r}")
            return
        after = [m for m in self._matches if m > self.source.cursor_line]
        self._match_idx = self._matches.index(after[0]) if after else 0
        self.source.goto(self._matches[self._match_idx])

    def _step_match(self, direction: int) -> None:
        if not self._matches:
            return
        self._match_idx = (self._match_idx + direction) % len(self._matches)
        self.source.goto(self._matches[self._match_idx])

    # -- command bar -----------------------------------------------------
    def _open_input(self, mode: str, prefix: str, initial: str) -> None:
        self._input_mode = mode
        cmd = self.cmd
        cmd.styles.display = "block"
        cmd.placeholder = {"command": "pdb/gdb command", "search": "search text", "stdin": "program input"}.get(mode, "")
        cmd.value = initial
        cmd.focus()
        # Stash the visual prefix as the border title so the user sees the mode.
        cmd.border_title = prefix

    def _dismiss_input(self) -> None:
        """Hide the command bar and return focus to the source."""
        self._input_mode = None
        self.cmd.value = ""
        self.cmd.styles.display = "none"
        self.source.focus()

    def _close_input(self) -> None:
        if self._input_mode == "stdin":
            # Cancelling stdin feeds an empty line so the program isn't wedged.
            self.session.provide_input("")
        self._dismiss_input()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        mode = self._input_mode
        text = event.value
        self._dismiss_input()
        if mode == "stdin":
            self.session.provide_input(text)
            self.out.write(f"<input> {text}")
        elif mode == "search":
            if text:
                self._do_search(text)
        elif text.strip():
            self._run_command(text.strip())

    def _run_command(self, text: str) -> None:
        parts = text.split()
        cmd, args = parts[0], parts[1:]
        file = self.source.file

        try:
            if cmd in ("break", "b"):
                self._cmd_break(text, file)
            elif cmd in ("clear", "cl"):
                self._cmd_clear(args[0], file)
            elif cmd in ("disable", "enable"):
                if not args:
                    raise ValueError("give breakpoint numbers")
                for number in args:
                    bp = self.session.breakpoints.set_enabled(int(number), cmd == "enable")
                    self.out.write(self._bp_text(f"{cmd.capitalize()}d breakpoint", bp))
                self._refresh_gutter()
            elif cmd in ("until", "unt", "u"):
                line = int(args[0]) if args else self.source.cursor_line
                self.session.run_to(file, line)
            elif cmd in ("display", "watch"):
                expr = text.split(None, 1)[1]
                self.session.add_watch(expr)
                self._refresh_watches()
                self.out.write(f"watching {expr}")
            elif cmd in ("undisplay", "unwatch"):
                expr = text.split(None, 1)[1]
                self.session.remove_watch(expr)
                self._refresh_watches()
            elif cmd in ("print", "p", "eval"):
                expr = text.split(None, 1)[1]
                self.out.write(f"{expr} = {self.session.evaluate(expr, self.frame_index)}")
            elif cmd in ("where", "bt", "backtrace"):
                self.stack.focus()
            elif cmd in ("run", "restart"):
                self._restart()
            elif cmd == "open":
                path = args[0]
                self.source.load(path, self.session.source_lines(path))
                self._refresh_gutter()
            elif cmd in ("q", "quit"):
                self._act_quit()
            else:
                self.out.write(f"unknown command: {cmd}")
        except (IndexError, ValueError) as exc:
            self.out.write(f"bad command: {text}  ({exc})")

    # -- breakpoint commands (pdb-style) ---------------------------------
    def _cmd_break(self, text: str, file: str) -> None:
        """``:break`` lists; ``:break LOC [if COND]`` sets, LOC as in parse_location."""
        rest = text.split(None, 1)[1] if " " in text.strip() else ""
        if not rest:
            self._list_breakpoints()
            return
        spec, _, cond = rest.partition(" if ")
        bp_file, line = parse_location(spec.strip(), file, self._search_dirs())
        bp = self.session.breakpoints.set(bp_file, line, cond.strip() or None)
        self._refresh_gutter()
        self.out.write(self._bp_text("Breakpoint", bp))

    def _cmd_clear(self, spec: str, file: str) -> None:
        """``:clear N`` removes breakpoint number N; ``:clear LOC`` the one at LOC."""
        if spec.isdigit():
            bp = self.session.breakpoints.clear_number(int(spec))
        else:
            bp_file, line = parse_location(spec, file, self._search_dirs())
            bp = self.session.breakpoints.clear(bp_file, line)
            if bp is None:
                raise ValueError(f"no breakpoint at {spec}")
        self._refresh_gutter()
        self.out.write(self._bp_text("Cleared breakpoint", bp))

    def _list_breakpoints(self) -> None:
        points = self.session.breakpoints.all()
        if not points:
            self.out.write("No breakpoints.")
            return
        self.out.write("\n".join(["Breakpoints:"] + [self._bp_text("", bp) for bp in points]))

    def _bp_text(self, prefix: str, bp: Breakpoint) -> str:
        text = f"{prefix} {bp.number} at {self._short_path(bp.file)}:{bp.line}".strip()
        if bp.condition:
            text += f" if {bp.condition}"
        if not bp.enabled:
            text += "  (disabled)"
        return text if prefix else "  " + text

    def _search_dirs(self) -> list[str]:
        return [os.path.dirname(self.session.path)]

    def _short_path(self, path: str) -> str:
        """*path* relative to the program's folder when it's inside it."""
        rel = os.path.relpath(path, os.path.dirname(self.session.path))
        return path if rel.startswith("..") else rel

    def _refresh_gutter(self) -> None:
        self.source.set_breakpoints(self.session.breakpoints.lines_for(self.source.file))

    def _restart(self) -> None:
        old = self.session
        if self.running:
            old.terminate()  # unwind the in-flight run before launching a fresh one
        self.session = DebugSession(old.path, old.argv[1:], instrument=old.instrument, module=old.module)
        # Carry breakpoints and watches across the restart.
        self.session.breakpoints.restore(old.breakpoints.snapshot())
        self.session.watches.restore(old.watches.snapshot())
        self.state = None
        self.running = True
        self.frame_index = 0
        self._inline_step = 0
        self.source.clear_inline()
        self.out.write("--- restart ---")
        self.session.start()
        self._set_status("Running…")
