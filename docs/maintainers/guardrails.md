# What CI checks, and why

Every check here answers a kind of fault that shipped at least once. They look at whole kinds, not at
one bug: a new tool, page, record, command or settings file is covered without anyone adding a test for it.
A fix still gets its own test as well.

`scripts/check` runs all of it except the browser test. CI also runs that one, on every pull request.

## The checks

| Kind of fault | What stops it |
| --- | --- |
| Two changes at once, one lost | `tests/watch.py`, in every test: a request that reads a record and writes over it fails the test. `store/change.py` has the calls that are safe |
| Stored data, an answer from a service or a settings file that is not what the code expects | mypy: parsed JSON is not `Any` (`scripts/mypy_json.py`), so it has to be checked before use. `tests/test_when_things_break.py` damages every kind of record, `tests/test_cli_with_damaged_files.py` every file the CLI reads |
| A service is down, and the person is told to reconnect or that a file is gone | `tests/test_when_things_break.py` takes each service down under every page and tool; `tests/test_upstream_faults.py` does it to each client |
| A sign-in is renewed with something missing, or ends; a change that was made is reported as failed | `tests/test_connections_last.py`, each connected service and every tool that changes something |
| A record that is gone or damaged lets someone in | `tests/test_when_things_break.py`: no rights may appear. `tests/test_what_is_closed_stays_closed.py`: nor when a record is copied into another's place |
| A closed file answers differently from one that does not exist | `tests/test_what_is_closed_stays_closed.py`, every tool that takes an id |
| Text other people wrote passes for ours, or lands in the log | The same file, every page and tool; `tests/watch.py` for the log |
| Odd input ends in a crash, a choice the form did not offer is saved, a form works without its token | `tests/test_odd_input.py`, every form, address and tool |
| A list stops early and does not say so | `tests/test_paged_to_the_end.py`, also at the furthest page; a new tool with a page or a limit has to be added there |
| A shell command is read differently from how bash runs it | `tests/test_shell_against_bash.py` makes up commands and runs them in bash. The weekly CI run tries new ones |
| A git option that starts a program is taken for a harmless one | `tests/test_git_against_git.py` gives each option of each git command a program and runs it in git |
| A hidden file can be read in the sandbox, or its container gets more rights | `tests/test_sandbox_never_leaks.py` makes random changes and looks for the hidden text; `tests/test_vm_clone.py` lists every right |
| `botrbac` crashes, repeats itself or loses rows on a wrong answer from the website | `tests/test_cli_with_a_bad_server.py`, every command |
| A page waits on dozens of calls to the database | `tests/watch.py`: one function may make 40 in a request |
| A page, a guide or an answer names something that is not there | `tests/test_says_what_is_there.py` for links, tabs, commands, names, the marked menu item and pages that do not exist; `tests/watch.py` for tools the reader does not have |
| A page looks broken | `tests/browser/dashboard/run.mjs`: every page at six sizes and in both colours: cut-off text, sideways scrolling, wrapped tabs, touching buttons, stray tick boxes, names below their icon, empty gaps, buttons too small for a thumb, contrast and labels |
| Records that pile up | `LASTING` in `tests/test_code_guards.py`: each record kept for good says what bounds it |
| Blocking the server, times without a zone, files not read as UTF-8, half-written files, no timeout, errors swallowed in silence | Ruff's rules in `pyproject.toml` and the rules in `tests/test_code_guards.py` |

## How much they catch

On 28 December 2026, 39 past bugs that the checks were not written against were put back one at a time:

- 10 were caught by these general checks.
- 26 more were caught by the test written with the bug's fix, or by another older test.
- 2 were caught by nothing, and are now. 1 could not be tried: a dependency's new major version.

So these do not replace a test for each fix. They are for the faults nobody has seen yet, and most of what
they missed was a decision only that feature knows (whose limit a file counts against, what a page says).

## When one fails

Fix the code. Each table of exceptions (`OVERWRITES_ON_PURPOSE`, `ONE_BY_ONE`, `LASTING`, `CUT_SHORT`, `OTHERS`) wants the
reason next to the entry: add one only when the reason holds for every caller, and never to get a change through.

A hole that the shell test finds prints the command and how to run it alone. Fix the reading, then add the
command to `tests/test_terminal_fix_protect.py` or `tests/test_terminal_fix_shell.py`.

## Adding one

When a fault ships, ask first what kind it is and whether a type, a lint rule or one of the tests above can
refuse the kind. Then put the fault back and see the check fail: a check that was never seen failing is
not known to work.
