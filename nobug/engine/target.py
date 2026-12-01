"""Resolve ``nobug -m package.module`` to the file ``python -m`` would run."""

from __future__ import annotations

import os
import sys
from importlib.machinery import PathFinder


class ModuleTargetError(Exception):
    """The module can't be run with ``-m`` (missing, not Python source, ...)."""


def find_module_file(name: str, search_path: list[str] | None = None) -> tuple[str, str]:
    """Return ``(path, module_name)`` for ``python -m name``.

    A package resolves to its ``__main__`` submodule, as ``python -m`` does.
    Nothing is imported: the parent packages run later, inside the debug
    session, so their output is captured. *search_path* defaults to what
    ``python -m`` searches, the current directory followed by ``sys.path``.
    """
    if search_path is None:
        search_path = [os.getcwd(), *sys.path]

    spec = None
    locations: list[str] | None = search_path
    parts = name.split(".")
    for i in range(len(parts)):
        if locations is None:
            parent = ".".join(parts[:i])
            raise ModuleTargetError(f"{parent!r} is not a package, so it has no {parts[i]!r} submodule")
        spec = PathFinder.find_spec(".".join(parts[: i + 1]), locations)
        if spec is None:
            raise ModuleTargetError(f"No module named {name!r}")
        locations = spec.submodule_search_locations

    if spec.submodule_search_locations is not None:
        main = PathFinder.find_spec(f"{name}.__main__", spec.submodule_search_locations)
        if main is None:
            raise ModuleTargetError(f"{name!r} is a package and has no __main__.py to run")
        spec, name = main, f"{name}.__main__"

    if not spec.origin or not spec.origin.endswith(".py"):
        raise ModuleTargetError(f"{name!r} is not a Python source file")
    return os.path.abspath(spec.origin), name
