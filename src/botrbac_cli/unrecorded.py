"""What "Record commands" leaves out: the words of a `botrbac handoff` command.

What is recorded is sealed to the website's key, so our server can open it. A sealed handoff says
that our server cannot read it, and its brief, notes and messages are typed as arguments of
`botrbac handoff`. So a text that holds such a command is not recorded. In its place goes which
handoff command it was, and which other programs ran in the same command line.

It reads a command with the hook's own code (protect.py), and a little more loosely. Like the
hook, it does not see a command that a script puts together itself. It
leaves out the whole text: the words can stand anywhere in it (`echo WORDS | botrbac handoff …`).
"""

import json
import re
import shutil
from typing import Any

from . import protect, sealing, shellcmd

ACTIONS = ("create", "accept", "return", "apply", "again", "message", "messages", "list", "show",
           "stop", "decline", "keys")  # fmt: skip
# `handoff` as a word of its own: not `docs/handoff.md`.
_NAME = re.compile(r"\bbotrbac(?:_cli)?\b")
_HANDOFF = re.compile(r"(?<![\w./-])handoff(?![\w./-])[\W_]*(\w*)")
_PROGRAM = re.compile(r"(?:.*[/\\])?botrbac(?:\.exe)?", re.IGNORECASE | re.DOTALL)
_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
_BETWEEN = re.compile(r"[;&|\n]")
_LONG = 100_000  # as far as the hook takes words apart
_FOLDERS = frozenset({"cwd", "workdir", "directory", "dir_path", "folder"})


def without_handoffs(text: str) -> str | None:
    """What to record in the place of `text`, or None when it holds no handoff command."""
    if text[:1] in ("{", "["):
        try:
            value = json.loads(text)
        except ValueError:
            value = None
        if isinstance(value, (dict, list)):
            kept = _in(value)
            return None if kept == value else sealing.describe(kept)
    return _note(text)


def _in(value: Any) -> Any:
    """A tool's input with each text that holds the command replaced."""
    if isinstance(value, str):
        return _note(value) or value
    if isinstance(value, list):
        words = [v for v in value if isinstance(v, str)]
        return _note(" ".join(words)) or [_in(v) for v in value]
    if isinstance(value, dict):
        named = {k: v for k, v in value.items() if str(k) not in _FOLDERS}
        # The program in one field and its arguments in another.
        if any(isinstance(v, str) and _PROGRAM.fullmatch(v.strip()) for v in named.values()):
            rest = " ".join(sealing.describe(v) for v in named.values())
            if said := _note(f"botrbac {rest}"):
                return said
        return {k: _in(v) for k, v in value.items()}
    return value


def _note(text: str) -> str | None:
    action = _action(text)
    if action is None:
        return None
    also = _others(text)
    return (
        f"botrbac handoff {action + ' ' if action else ''}… [the rest is not recorded: "
        f"handoffs can be sealed.{also}]"
    )


def _action(text: str) -> str | None:
    """Which handoff command the text holds, "" when that is not clear, None when none."""
    readings = [*protect._readings(text), _QUOTED.sub(lambda q: _BETWEEN.sub(" ", q[0]), text)]
    if len(text) <= _LONG:
        # With variables filled in, in this line and in one inside quotes (`sh -c '…'`).
        readings += [_filled(text), _filled(re.sub(r"[\"']", ";", text))]
    for reading in protect._normalised(readings):
        for command in _BETWEEN.split(reading):
            name = _NAME.search(command)
            if name and (match := _HANDOFF.search(command, name.end())):
                return match[1] if match[1] in ACTIONS else ""
    return None


def _filled(text: str) -> str:
    known = protect._assigned(protect._lex(protect._expanded(text, protect._NOTHING_KNOWN)[0]))
    return protect._expanded(text, known)[0]


def _others(text: str) -> str:
    """The other programs in the same command line, by name. Only names of programs that are
    here: a word that was read as one by mistake can be one of the words."""
    try:
        names = [name for name in shellcmd.programs(text) if not _PROGRAM.fullmatch(name)]
    except shellcmd.CommandError:
        return " What else was in this text could not be read."
    here = [name for name in names if shutil.which(name)]
    if len(here) < len(names):
        here.append("a program that is not known here")
    return f" The same command also runs: {', '.join(here)}." if here else ""
