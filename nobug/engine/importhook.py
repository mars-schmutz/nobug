"""Import hook that instruments the program's own modules as they're imported.

The main script is instrumented directly by the session; this extends the same
treatment to every user module it imports, so recorded values (call results)
work in any file you step through. Stdlib and third-party modules load normally.
"""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import importlib.util
from collections.abc import Callable
from types import CodeType, ModuleType

# (source, path) -> (code, extra module globals)
Compiler = Callable[[str, str], tuple[CodeType, dict[str, object]]]


class InstrumentingFinder(importlib.abc.MetaPathFinder):
    """Placed first on ``sys.meta_path`` for the duration of a run."""

    def __init__(self, is_user_file: Callable[[str], bool], compiler: Compiler) -> None:
        self._is_user_file = is_user_file
        self._compiler = compiler

    def find_spec(self, fullname, path, target=None):
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if (
            spec is None
            or not isinstance(spec.loader, importlib.machinery.SourceFileLoader)
            or not self._is_user_file(spec.origin)
        ):
            return None  # let the normal import machinery handle it
        spec.loader = _InstrumentingLoader(fullname, spec.origin, self._compiler)
        return spec


class _InstrumentingLoader(importlib.machinery.SourceFileLoader):
    """Compiles through the session instead of reading or writing ``.pyc`` files,
    so an instrumented module never lands in the bytecode cache."""

    def __init__(self, fullname: str, path: str, compiler: Compiler) -> None:
        super().__init__(fullname, path)
        self._compiler = compiler

    def exec_module(self, module: ModuleType) -> None:
        source = importlib.util.decode_source(self.get_data(self.path))
        code, extra_globals = self._compiler(source, self.path)
        module.__dict__.update(extra_globals)
        exec(code, module.__dict__)
