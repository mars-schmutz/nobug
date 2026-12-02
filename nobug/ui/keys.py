"""The keymap. Every binding lives here.

Debugger shortcuts come first, vim handles navigation. The debug-control keys
are pdb's single letters so the muscle memory transfers to pdb/gdb, and vim
fills in the navigation gaps those letters leave.

Each map is ``token -> action name``. A token is the printable character (case
matters, ``G`` vs ``g``), or for control keys the Textual key name (``ctrl+d``).
The App turns action names into method calls, so rebinding means editing these
dicts.
"""

from __future__ import annotations

# Debug control: pdb/gdb single-letter commands. None of these collide with the
# vim motion keys below.
DEBUG_KEYS = {
    "s": "step_into",          # pdb s
    "n": "step_over",          # pdb n
    "r": "step_out",           # pdb r (gdb finish)
    "c": "continue_",          # pdb c
    "ctrl+c": "interrupt",     # pdb ctrl+c, pause a running program
    "i": "interrupt",          # same, for terminals that eat ctrl+c
    "b": "toggle_breakpoint",  # pdb b, at the source cursor line
    "p": "print_expr",         # pdb p, opens ':print '
    "P": "pin_expr",           # opens ':display '
    "e": "expr_into",          # Thonny F7: next piece of the line, entering calls
    "E": "expr_over",          # Thonny F6: finish the highlighted piece, show its value
    "u": "frame_up",           # pdb u, toward the caller
    "d": "frame_down",         # pdb d, toward the callee
    "q": "quit",               # pdb q
    "?": "help",
}

# Navigation: vim, filling the gaps the debugger letters leave.
NAV_KEYS = {
    "j": "cursor_down",
    "k": "cursor_up",
    "h": "collapse",
    "l": "expand",
    "G": "goto_bottom",
    "ctrl+d": "half_down",
    "ctrl+u": "half_up",
    "ctrl+n": "search_next",   # 'n' is step-over, so search-repeat moves here
    "ctrl+p": "search_prev",
    # Resize the focused panel. Bare symbols, no ctrl: terminals can't reliably
    # send ctrl+symbol, which is why vim hides resize behind the ctrl+w prefix.
    "+": "grow_height",
    "_": "shrink_height",
    ">": "grow_width",
    "<": "shrink_width",
    "z": "zoom_panel",         # maximize the focused panel full-screen, or restore
}

# Multi-key prefixes handled specially by the App.
PREFIX_GG = "g"        # gg -> goto_top
PREFIX_WINDOW = "ctrl+w"  # ctrl+w h/j/k/l -> move panel focus

# Mode-entry tokens.
ENTER_COMMAND = ":"
ENTER_SEARCH = "/"

HELP_TEXT = """\
nobug commands

  DEBUG CONTROL
    s  step into       n  step over      r  step out (return)
    c  continue        b  toggle breakpoint at cursor line
    ctrl+c / i         pause the running program (e.g. an infinite loop)
    u  frame up        d  frame down
    p  print/eval expr P  pin (display) expr      q  quit
    e  evaluate the line one piece at a time, entering calls (Thonny F7)
    E  finish the highlighted piece and show its value (Thonny F6)

  NAVIGATION (vim)
    j/k  down/up       h/l  collapse/expand   gg/G  top/bottom
    ctrl+d / ctrl+u    half page down/up
    ctrl+w h/j/k/l     move focus between panels   Tab  cycle focus
    /  search          ctrl+n / ctrl+p  next/prev match
    +/_ taller/shorter  >/< wider/narrower  (focused panel)
    z  zoom the focused panel full-screen (press again to restore)

  COMMAND BAR (:) 
    :break            list breakpoints (numbered)
    :break LOC [if C] set; LOC is N, :N, or file.py:N
    :clear NUM|LOC    :disable NUM...   :enable NUM...
    :until [N]        :display E   :undisplay E  :print E
    :where /:bt       :run /:restart   :open PATH   :q
"""
