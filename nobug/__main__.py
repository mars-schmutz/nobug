"""Entry point: ``nobug [--no-instrument] SCRIPT [args...]`` or ``nobug -m MODULE [args...]``."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field

from . import __version__
from .engine.session import DebugSession
from .engine.target import ModuleTargetError

USAGE = """\
usage: nobug [--no-instrument] SCRIPT [args...]
       nobug [--no-instrument] -m MODULE [args...]
  -v, --version     print nobug's version and exit
  -m MODULE         run a module the way `python -m MODULE` does
  --no-instrument   skip AST instrumentation of sub-expressions
                    (faster; disables real call-result capture)"""


class UsageError(Exception):
    pass


@dataclass
class Args:
    target: str
    is_module: bool = False
    instrument: bool = True
    program_args: list[str] = field(default_factory=list)


def parse_args(argv: list[str]) -> Args | str:
    """Parse nobug's options. Everything after the target belongs to the
    debugged program. Returns the text to print for --help / --version."""
    instrument = True
    while argv and argv[0].startswith("-"):
        opt, argv = argv[0], argv[1:]
        if opt in ("-h", "--help"):
            return USAGE
        if opt in ("-v", "--version"):
            return f"nobug {__version__}"
        if opt == "--no-instrument":
            instrument = False
        elif opt == "-m":
            if not argv:
                raise UsageError("-m needs a module name")
            return Args(argv[0], is_module=True, instrument=instrument, program_args=argv[1:])
        else:
            raise UsageError(f"unknown option {opt}")
    if not argv:
        raise UsageError("no script given")
    return Args(argv[0], instrument=instrument, program_args=argv[1:])


def make_session(args: Args) -> DebugSession:
    if args.is_module:
        return DebugSession.for_module(args.target, args.program_args, instrument=args.instrument)
    if not os.path.isfile(args.target):
        raise UsageError(f"no such file: {args.target}")
    return DebugSession(args.target, args.program_args, instrument=args.instrument)


def main() -> int:
    try:
        args = parse_args(sys.argv[1:])
        if isinstance(args, str):
            print(args)
            return 0
        session = make_session(args)
    except (UsageError, ModuleTargetError) as exc:
        print(f"nobug: {exc}\n{USAGE}" if isinstance(exc, UsageError) else f"nobug: {exc}", file=sys.stderr)
        return 1

    # Import the UI lazily so the engine can be used / tested without Textual.
    from .ui.app import NobugApp

    NobugApp(session).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
