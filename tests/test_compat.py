"""Programs should behave the same under nobug as under plain Python."""

import subprocess
import sys
import textwrap

import pytest

SHAPES = """\
    from dataclasses import dataclass

    @dataclass
    class Shape:
        name: str
        sides: "int" = 0

    def area(width: float, height: float = 1.0) -> float:
        return width * height
    """

PROGRAM = """\
    import annotationlib, inspect, pickle, sys, typing
    from dataclasses import dataclass, fields
    from shapes import Shape, area

    @dataclass
    class Point:
        x: int
        y: "list[int]"

    limit: int = 3

    print(pickle.loads(pickle.dumps(Point(1, [2]))))
    print(typing.get_type_hints(Point), typing.get_type_hints(Shape))
    print(inspect.signature(Point), inspect.signature(area))
    print([f.type for f in fields(Point)], [f.type for f in fields(Shape)])
    print(annotationlib.get_annotations(area, format=annotationlib.Format.STRING))
    print(annotationlib.get_annotations(sys.modules[__name__]))
    print(sys.modules["__main__"].Point is Point, __name__)
    """


@pytest.mark.parametrize("instrument", [True, False])
def test_output_matches_plain_python(debug, tmp_path, instrument):
    d = debug(PROGRAM, files={"shapes.py": SHAPES}, instrument=instrument)
    state = d.run_to_end()
    assert state.message == "Program finished."
    expected = subprocess.run(
        [sys.executable, "main.py"], cwd=tmp_path, capture_output=True, text=True, check=True
    ).stdout
    output = [line for line in d.output.splitlines() if not line.startswith("[nobug]")]
    assert output == expected.splitlines()


def test_main_module_is_restored(debug):
    before = sys.modules["__main__"]
    debug("print(__name__)\n").run_to_end()
    assert sys.modules["__main__"] is before


def test_annotated_lines_still_record_values(debug):
    d = debug(
        textwrap.dedent("""\
            def double(n: int) -> int:
                return n * 2
            total: int = double(4) + 1
            print(total)
            """)
    )
    d.wait()
    d.do(d.session.step_over)
    state = d.do(d.session.step_over)
    assert ("double(4)", "8") in {(s.text, s.value_text) for s in state.ran_steps}
