"""Persistent breakpoint storage in SQLite under the user config dir.

Both things we could key a breakpoint on drift between sessions: line numbers
shift when lines move above them, and line text changes when the line is edited.
So we store both and re-anchor on load (see :func:`reanchor`) rather than trust
either alone.
"""

from __future__ import annotations

import os
import sqlite3

_SCHEMA = """
CREATE TABLE IF NOT EXISTS breakpoints (
    file      TEXT    NOT NULL,
    line      INTEGER NOT NULL,
    content   TEXT    NOT NULL,
    condition TEXT,
    PRIMARY KEY (file, line)
)
"""


def config_dir() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "nobug")


def default_db_path() -> str:
    return os.path.join(config_dir(), "breakpoints.db")


class BreakpointStore:
    """Store of ``(file, line, content, condition)`` rows. *file* is expected
    pre-normalized so keys match the rest of the engine. Each op opens its own
    connection — breakpoints toggle at human speed, so cost is irrelevant and it
    avoids sharing a connection across threads."""

    def __init__(self, path: str | None = None) -> None:
        self.path = path or default_db_path()
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with self._connect() as conn:
            conn.execute(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path)

    def save(self, file: str, line: int, content: str, condition: str | None = None) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO breakpoints (file, line, content, condition) VALUES (?, ?, ?, ?)",
                (file, line, content, condition),
            )

    def delete(self, file: str, line: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM breakpoints WHERE file = ? AND line = ?", (file, line))

    def move(self, file: str, old_line: int, new_line: int, content: str, condition: str | None) -> None:
        if old_line == new_line:
            return
        with self._connect() as conn:
            conn.execute("DELETE FROM breakpoints WHERE file = ? AND line = ?", (file, old_line))
            conn.execute(
                "INSERT OR REPLACE INTO breakpoints (file, line, content, condition) VALUES (?, ?, ?, ?)",
                (file, new_line, content, condition),
            )

    def load(self, file: str) -> list[tuple[int, str, str | None]]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT line, content, condition FROM breakpoints WHERE file = ? ORDER BY line",
                (file,),
            ).fetchall()


def reanchor(lines: list[str], saved_line: int, content: str) -> int | None:
    """Best-effort current line for a saved breakpoint, or None if unresolvable.
    ``lines`` is the file's current contents (1-based); ``content`` is the
    stripped text the breakpoint was saved against."""
    n = len(lines)
    stored = content.strip()
    in_range = 1 <= saved_line <= n

    if in_range and lines[saved_line - 1].strip() == stored:
        return saved_line

    # Text moved: chase it to the occurrence nearest its old line. Blank anchors
    # match too much noise, so skip the search for them.
    if stored:
        matches = [i + 1 for i, ln in enumerate(lines) if ln.strip() == stored]
        if matches:
            return min(matches, key=lambda i: (abs(i - saved_line), i))

    # Text gone (edited in place): keep the number if it still exists.
    return saved_line if in_range else None
