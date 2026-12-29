"""What the shell-command modules share: the error, a command's words, and which words
the shell could still change (shellcmd.py reads them; gitcmd.py, progopts.py and
envvars.py judge them)."""

import re
from collections.abc import Iterable
from typing import NamedTuple


class CommandError(ValueError):
    """A command botrbac cannot check; the message says why (never the command)."""


class Token(NamedTuple):
    text: str
    is_op: bool
    # A word: whether any of it was quoted or escaped. An operator: whether it follows
    # a word with nothing between them (`2>f`), which is what makes `2` a file descriptor.
    quoted_or_glued: bool
    # A word: its text without the parts in single quotes and without a commit heredoc,
    # the parts bash may still expand. Equal to `text` for an operator.
    exposed: str = ""
    # A word: whether it holds a commit heredoc (`"$(cat <<'EOF' … )"`), which runs cat.
    heredoc: bool = False
    # A word: its text outside any quotes and not escaped, where the shell still splits
    # words and expands globs and braces.
    unquoted: str = ""


# Unquoted text the shell can turn into more words, or none.
SPLITTABLE = re.compile(r"[$*?\[\]{}]")
# `$X`, or `${…}` with all that is inside: `${X/a/--exec=b}` is not the value of X.
_VARIABLE = re.compile(r"\$(?:\{([^}]*)\}|([A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-]))")
_ASSIGNED = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)\Z", re.DOTALL)
# Always a folder, and setting them is refused (envvars.py): never an option.
_FOLDER_VARIABLES = frozenset({"HOME", "PWD"})


class Values:
    """What the command itself says its variables hold. Only a variable set in the same
    command, to plain text that cannot be read as an option, is known; the rest (`read
    X`, the environment, `$1`) could hold anything."""

    def __init__(self, tokens: Iterable[Token]) -> None:
        self._literal: dict[str, str] = {}
        unknown: set[str] = set()
        for token in tokens:
            if token.is_op:
                continue
            match = _ASSIGNED.match(token.text)
            if match is None:
                unknown.add(token.text)  # `read X`, `printf -v X`
                continue
            name, value = match.groups()
            plain = "$" not in value and not re.search(r"[\s*?\[{~]", value)
            if not plain or value[:1] in ("", "-") or self._literal.get(name, value) != value:
                unknown.add(name)
            self._literal[name] = value
        glued = [t for t in unknown if t[:1] == "-"]  # `printf -vX`
        self._literal = {
            name: value
            for name, value in self._literal.items()
            if name not in unknown and not any(t.endswith(name) for t in glued)
        }

    def known(self, name: str) -> bool:
        return name in _FOLDER_VARIABLES or name in self._literal

    def text(self, token: Token) -> str | None:
        """The word with its known variables written out, or None when one is not known
        (or the shell could split or expand the word in another way)."""
        if SPLITTABLE.search(re.sub(r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?", "", token.unquoted)):
            return None
        text = token.text
        if "$" not in token.exposed:
            return text
        out = re.sub(
            r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))",
            lambda m: self._literal.get(m[1] or m[2], m[0]),
            text,
        )
        return None if "$" in out else out

    def could_be_option(self, token: Token) -> bool:
        """Whether the shell could turn this word into an option, or into more words:
        `$X`, `"$X"`, `a$X`, `*` (a file can be called `--exec=…`), `{--exec=x,y}`."""
        text, exposed, bare = token.text, token.exposed, token.unquoted
        names = [inner or plain for inner, plain in _VARIABLE.findall(exposed)]
        opaque = [n for n in names if not self.known(n)]
        starts = text[:1] == "$" and exposed[:1] == "$"
        if opaque and (starts or "$" in bare):
            return True
        if "$" in exposed and not names and starts:
            return True
        if text[:1] == "-":
            return bool(SPLITTABLE.search(bare))
        return bare[:1] in ("*", "?", "[") or (bare[:1] == "{" and text != "{}")

    def an_option_could_hide(self, words: list[Token]) -> bool:
        """Whether any of a command's words could turn into an option (could_be_option),
        up to a `--` that ends them: one after a word that is not an option itself, whose
        value it could be (`-o -- --exec=x`)."""
        for before, token in zip([None, *words], words, strict=False):
            if token.text == "--" and (before is None or before.text[:1] != "-"):
                return False
            if self.could_be_option(token):
                return True
        return False


# Whole options that an option in a list below starts with (`--textconv`,
# `--checkpoint-action`): written out like this they are themselves.
_OWN_NAMES = frozenset({"--text", "--checkpoint"})


def option(word: str, options: tuple[str, ...], takes_value: str) -> tuple[str, str]:
    """(which of `options` a word gives, its value written in the same word): `--exec=x`,
    `--exec`, `-x`, `-xcmd`, or a run of short flags with one in it (`-ix`). A long
    option counts however far it is written out (`--exe`, `--upload-pac`), as git and
    GNU programs read it. A short option that takes a value (`takes_value`) ends the
    run: the rest of the word is that value."""
    name, _, value = word.partition("=")
    for wanted in options:
        if wanted.startswith("--"):
            if len(name) > 2 and wanted.startswith(name) and name not in _OWN_NAMES:
                return wanted, value
        elif word[:1] == "-" and word[1:2] != "-":
            for i, letter in enumerate(word[1:], 2):
                if letter == wanted[1]:
                    return wanted, word[i:]
                if letter in takes_value:
                    break
    return "", ""
