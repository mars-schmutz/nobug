"""Thread-safe breakpoint store.

The UI thread mutates this while the debuggee thread reads it from inside the
trace hook, hence the lock. Files are keyed by real path so a breakpoint set
from the UI matches the filename CPython reports for a frame.

Each breakpoint gets a number when it's created, like pdb's, which ``:enable``,
``:disable`` and ``:clear`` refer to. Numbers are never reused within a session
(or across ``:restart``, which carries the store over).
"""

from __future__ import annotations

import dataclasses
import functools
import os
import threading
from dataclasses import dataclass


@functools.cache
def normalize(path: str) -> str:
    """Canonical key for a source file. Every filename comparison goes through it.

    Cached because the tracer calls it on every executed line, and ``realpath``
    hits the filesystem each time.
    """
    return os.path.realpath(path)


def parse_location(spec: str, current_file: str, search_dirs: list[str]) -> tuple[str, int]:
    """Parse a pdb-style location: ``42`` or ``:42`` (in *current_file*) or
    ``file.py:42``. A relative file is looked up from the cwd, then *search_dirs*."""
    name, _, line = spec.rpartition(":")
    if not line.isdigit():
        raise ValueError(f"not a line number: {line!r}")
    if not name:
        return current_file, int(line)
    for base in ("", *search_dirs):
        candidate = os.path.join(base, name)
        if os.path.isfile(candidate):
            return os.path.abspath(candidate), int(line)
    raise ValueError(f"no such file: {name}")


@dataclass
class Breakpoint:
    number: int
    file: str  # normalized
    line: int
    condition: str | None = None
    enabled: bool = True


class Breakpoints:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._points: dict[tuple[str, int], Breakpoint] = {}
        self._next_number = 1

    def _add(self, key: tuple[str, int], condition: str | None) -> Breakpoint:
        bp = Breakpoint(self._next_number, key[0], key[1], condition)
        self._next_number += 1
        self._points[key] = bp
        return bp

    def toggle(self, file: str, line: int, condition: str | None = None) -> Breakpoint | None:
        """Add or remove the breakpoint at a location. Returns the new
        breakpoint, or None if one was removed."""
        key = (normalize(file), line)
        with self._lock:
            if self._points.pop(key, None) is not None:
                return None
            return dataclasses.replace(self._add(key, condition))

    def set(self, file: str, line: int, condition: str | None = None) -> Breakpoint:
        """Add a breakpoint, or update the condition of the one already there
        (keeping its number) and re-enable it."""
        key = (normalize(file), line)
        with self._lock:
            bp = self._points.get(key)
            if bp is None:
                bp = self._add(key, condition)
            else:
                bp.condition, bp.enabled = condition, True
            return dataclasses.replace(bp)

    def clear(self, file: str, line: int) -> Breakpoint | None:
        with self._lock:
            return self._points.pop((normalize(file), line), None)

    def clear_number(self, number: int) -> Breakpoint:
        with self._lock:
            key = self._key_for(number)
            return self._points.pop(key)

    def set_enabled(self, number: int, enabled: bool) -> Breakpoint:
        with self._lock:
            bp = self._points[self._key_for(number)]
            bp.enabled = enabled
            return dataclasses.replace(bp)

    def _key_for(self, number: int) -> tuple[str, int]:
        for key, bp in self._points.items():
            if bp.number == number:
                return key
        raise ValueError(f"no breakpoint number {number}")

    def all(self) -> list[Breakpoint]:
        """Copies of every breakpoint, by number."""
        with self._lock:
            return sorted((dataclasses.replace(bp) for bp in self._points.values()), key=lambda b: b.number)

    def lines_for(self, file: str) -> dict[int, bool]:
        """``line -> enabled`` for the breakpoints in *file* (for the source gutter)."""
        target = normalize(file)
        with self._lock:
            return {line: bp.enabled for (f, line), bp in self._points.items() if f == target}

    def snapshot(self) -> tuple[list[Breakpoint], int]:
        with self._lock:
            return [dataclasses.replace(bp) for bp in self._points.values()], self._next_number

    def restore(self, snapshot: tuple[list[Breakpoint], int]) -> None:
        points, next_number = snapshot
        with self._lock:
            self._points = {(bp.file, bp.line): dataclasses.replace(bp) for bp in points}
            self._next_number = next_number

    def hits(self, file: str, line: int, frame) -> bool:
        """Whether execution at (file, line) should break in this *frame*."""
        key = (normalize(file), line)
        with self._lock:
            bp = self._points.get(key)
            if bp is None or not bp.enabled:
                return False
            condition = bp.condition
        if condition is None:
            return True
        try:
            return bool(eval(condition, frame.f_globals, frame.f_locals))
        except Exception:
            # A broken condition shouldn't silently swallow the breakpoint.
            return True
