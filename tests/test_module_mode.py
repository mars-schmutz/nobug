import subprocess
import sys

import pytest

from nobug import __version__
from nobug.__main__ import USAGE, UsageError, parse_args
from nobug.engine.target import ModuleTargetError, find_module_file

PACKAGE = {
    "app/__init__.py": "print('init', __name__)\n",
    "app/util.py": "def greet(name):\n    message = 'hi ' + name\n    return message\n",
    "app/tool.py": """\
        import sys
        from .util import greet
        from . import util

        print(greet(sys.argv[1]))
        print(__name__, __package__, __spec__.name, util.__name__)
        print(sys.argv[0].endswith('tool.py'), sys.argv[1:])
        """,
    "app/__main__.py": "print('main of', __package__)\n",
}


def _python_m(tmp_path, *args: str) -> str:
    return subprocess.run(
        [sys.executable, "-m", *args], cwd=tmp_path, capture_output=True, text=True, check=True
    ).stdout


def test_output_matches_python_m(debug_module, tmp_path):
    d = debug_module("app.tool", PACKAGE, ["ada", "-x"])
    d.run_to_end()
    assert d.output.splitlines()[-4:] == _python_m(tmp_path, "app.tool", "ada", "-x").splitlines()


def test_package_runs_its_main(debug_module, tmp_path):
    d = debug_module("app", PACKAGE)
    d.run_to_end()
    assert d.output.splitlines()[-2:] == _python_m(tmp_path, "app").splitlines()


def test_first_pause_is_in_the_module(debug_module):
    d = debug_module("app.tool", PACKAGE, ["ada"])
    state = d.wait()
    assert (state.file.endswith("tool.py"), state.line) == (True, 1)
    assert "init app" in d.output  # parent package ran first, captured


def test_step_into_relatively_imported_function(debug_module):
    d = debug_module("app.tool", PACKAGE, ["ada"])
    state = d.wait()
    while state.line != 5:
        state = d.do(d.session.step_over)
    state = d.do(d.session.step_into)
    assert (state.func, state.line) == ("greet", 2)
    state = d.do(d.session.step_over)
    assert dict((k, v.text) for k, v in state.stack[0].locals)["message"] == '"hi ada"'


def test_crash_in_parent_package_init(debug_module):
    d = debug_module("bad.tool", {"bad/__init__.py": "x = 1 / 0\n", "bad/tool.py": "print('never')\n"})
    state = d.wait()
    assert (state.event, state.line) == ("exception", 1)
    assert state.file.endswith("__init__.py")


@pytest.mark.parametrize(
    ("files", "name", "error"),
    [
        ({}, "nothere", "No module named 'nothere'"),
        ({"lib/__init__.py": ""}, "lib", "has no __main__.py"),
        ({"single.py": ""}, "single.sub", "is not a package"),
    ],
)
def test_find_module_errors(tmp_path, files, name, error):
    for rel, src in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(src)
    with pytest.raises(ModuleTargetError, match=error):
        find_module_file(name, [str(tmp_path)])


def test_parse_args():
    assert parse_args(["script.py", "-v"]).program_args == ["-v"]
    args = parse_args(["--no-instrument", "-m", "pkg.mod", "--flag", "x"])
    assert (args.target, args.is_module, args.instrument, args.program_args) == ("pkg.mod", True, False, ["--flag", "x"])
    assert parse_args(["--help"]) == USAGE
    assert parse_args(["--version"]) == parse_args(["-v"]) == f"nobug {__version__}"
    for bad in ([], ["-m"], ["--bogus", "x.py"]):
        with pytest.raises(UsageError):
            parse_args(bad)


def test_strings_display_double_quoted():
    from nobug.engine.state import short_repr

    assert short_repr("hi") == '"hi"'
    assert short_repr("it's") == '"it\'s"'
    assert short_repr('say "hi"') == r'"say \"hi\""'
    assert short_repr("a\\b\n\t\x00é") == r'"a\\b\n\t\x00é"'
    assert short_repr("x" * 500, 10) == '"xxxxxxxx…'


def test_containers_display_strings_double_quoted():
    from nobug.engine.state import short_repr

    cyclic = ["a"]
    cyclic.append(cyclic)
    assert short_repr(["a", ("b",), {"k": {"v"}}]) == '["a", ("b",), {"k": {"v"}}]'
    assert short_repr(frozenset({"x"})) == 'frozenset({"x"})'
    assert short_repr(cyclic) == '["a", [...]]'
    assert short_repr([[], (), {}, set(), 1.5, None]) == "[[], (), {}, set(), 1.5, None]"
    assert short_repr(list(range(1000)), 20) == "[0, 1, 2, 3, 4, 5, …"
