# nobug

A terminal debugger for Python that mixes a little bit of pdb and Thonny.

It works like kind of like `pdb` where you set breakpoints and step through the code.
It also borrows the expression evaluation feature from Thonny, where you can see how
a line will evaluate (with some caveats).

The main purpose of this project is to help teach students Python basics as well as
help them become familiar with the terminal.

## Install

Dependencies:

- uv Python project manager
- Python 3.14 or newer

Once you have those installed you can clone the repo,
navigate into it and install the tool:

```
git clone <repo>
cd <repo>
uv tool install .
```

To install updates, just pull the changes and then reinstall with uv:

```
git pull
uv tool install . --reinstall
```

## Usage

```
nobug script.py [args...]          # debug a script
nobug -m package.module [args...]  # debug a module, like `python -m`
nobug --no-instrument script.py    # faster, but no recorded call results
nobug --version                    # print the installed version
```

With `-m`, nobug finds the module from the current directory, sets up its
package so relative imports work, and runs a package's `__main__.py` if you
name the package itself.

## Development

Run the test suite with `uv run pytest`.

## UI

- **Source**: File to debug.
- **Expression**: the current line broken into its sub-expressions and their
  values (e.g. `subtotal + price → 100`), updated every step. While you step
  through a line with `e`/`E`, it lists each value the line has produced so far.
- **Watches**: pinned variables that re-evaluate each step.
- **Stack / Locals**: the call stack and the selected frame's variables.
- **Console**: the program's own stdout/stdin.

## Keys

nobug mostly uses pdb commands and uses vim commands for navigation
gaps. Press `?` in the app for the full list.

| Key                                      | Action                       |
| ---------------------------------------- | ---------------------------- |
| `s`                                      | step into                    |
| `n`                                      | step over                    |
| `r`                                      | step out                     |
| `c`                                      | continue                     |
| `ctrl+c` / `i`                           | pause the running program    |
| `b`                                      | breakpoint at cursor         |
| `u`/`d`                                  | stack frame up/down          |
| `p` / `P`                                | print / pin expression       |
| `e`                                      | evaluate the next piece      |
| `E`                                      | finish the highlighted piece |
| `j`/`k`                                  | move cursor down/up          |
| `gg`/`G`                                 | top / bottom                 |
| `ctrl+d`/`ctrl+u`                        | half-page                    |
| `ctrl+w h/j/k/l`, `TAB`, or mouse clicks | move panel focus             |
| `/` then `ctrl+n`/`ctrl+p`               | search                       |
| `q`                                      | quit                         |
| `:`                                      | command bar                  |

When a step leaves a function (`n` or `s` on its `return`, or `r`), nobug stops
back on the line that called it, like pdb and gdb do, even if that line is
halfway through running.

The `:` command bar accepts other pdb commands: `:until`, `:display EXPR`,
`:undisplay EXPR`, `:print EXPR`, `:where`/`:bt`, `:run`/`:restart`,
`:open PATH`, `:q`.

After `u`/`d`, `:print` and the watches use the selected frame's variables,
like pdb.

Breakpoints are numbered like pdb's and work across files:

| Command                    | Action                                          |
| -------------------------- | ----------------------------------------------- |
| `:break`                   | list all breakpoints                            |
| `:break LOC [if COND]`     | set one; `LOC` is `42`, `:42`, or `file.py:42`  |
| `:clear N` / `:clear LOC`  | remove breakpoint number `N`, or the one at LOC |
| `:disable N` / `:enable N` | turn breakpoints off/on without removing them   |

Disabled breakpoints show as `○` in the gutter.

## When Your Program Crashes

If the program raises an exception that nothing catches, nobug pauses on the
line that raised it instead of exiting. The traceback is printed to the console,
and the stack, locals, watches, `u`/`d`, and `:print` all work as usual so you
can see what went wrong. Press `c` or `q` to let the program end.

## Stepping Through Expressions

`e` and `E` work like Thonny's Step into (F7) and Step over (F6). Each press
runs the program a little further, and the source line shows how far it has
got: pieces that have run are replaced by their values, and the piece about to
run is highlighted in yellow, or in green once it has just become a value.

For `my_func(2)`, pressing `e` highlights the call, then the `2`, then the call
again (its arguments are ready), and then steps into `my_func`. Keep pressing
`e` and you come back out to see `my_func(2)` replaced by `4`. Pressing `E` at
any point finishes the highlighted piece in one go, so `E` on the call shows the
`4` straight away. `E` at the start of a line runs the whole statement (a
whole loop, for `for` or `while`), stopping early at a breakpoint.

Values come from the program actually running, so calls run once, at the moment
they really happen, with any side effects. `s`, `n`, `r`, and `c` still work from
the middle of a line, and `u` shows how far a caller has got with the line that
called into the current function.

Two differences from Thonny: the progress is drawn on the source line itself, so
only the line being evaluated is shown for an expression that spans several
lines; and `E` stops to show the result of the piece it finished (like the `4`
above) before moving on, where Thonny sometimes skips straight to the next
statement.

With `--no-instrument`, nothing reports its value as it runs, so `e` falls back
to the preview described below and `E` steps over the line.

## Evaluation Caveats

The expression panel predicts a line before it runs, so it has to avoid
changing your program just by looking at it. It only evaluates sub-expressions
that can't have side effects, so it won't evaluate `await`, `yield`, walrus (`:=`), or function
calls.

The one exception is a short list of builtin functions, so a line like
`x = str((4 + 7) / (6 + 8))` resolves all the way down instead of stopping at the
inner float:

```
abs  ascii  bin  bool  chr  float  format  hex  int  len  oct  ord  repr  round  str
```

Two cases worth knowing about if the preview isn't what you expect:

- **Shadowing disables the preview.** A builtin is matched by identity, so if
  you rebind one of these names (`str = my_formatter`, a local `len`, an import,
  etc.), nobug sees that the name no longer points at the real builtin and
  skips evaluating that call rather than running your version.
- **User-defined dunder functions/methods still run.** These builtins call into a value's `__str__`,
  `__repr__`, `__len__`, `__format__`, `__bool__`, and so on. So previewing `str(obj)`
  runs `obj.__str__`, and if that method has side
  effects, they happen during the preview. Calls whose arguments have
  side effects (`str(items.pop())`) aren't previewed.

Everything else (user-defined functions, non-whitelisted builtins) isn't run early.
Their real return values show up as you step through the line with `e`/`E`, or
in the last evaluated view after you step over it with `n`. This works in your
script and in any of your own modules it imports, but not inside installed
packages or the standard library.

## Virtual Environments

nobug runs your program in its own interpreter but resolves your program's
imports against a virtual environment if it finds one, so your project's
dependencies (`fastapi`, etc.) work. In order it looks for:

1. the activated venv (`$VIRTUAL_ENV`), else
2. a `.venv`/`venv` beside the script, else
3. a `.venv`/`venv` in the current directory.

If it finds none, it runs against the plain interpreter. Whichever it picks is
noted in the console at startup. Because nobug borrows the venv's packages rather
than relaunching under its interpreter, a venv built for a different Python
version than the one running nobug may fail to import compiled packages.

## Other Limitations

- Single-threaded target programs only (the tracer assumes one thread).
- Stepping stays in your code; it doesn't descend into the stdlib.

## Planned Features

- It would be nice to support different themes
- Evaluation support for `list` and `set` builtins
