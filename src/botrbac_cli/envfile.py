"""Gemini CLI's `.env` files: what an agent may put in them.

Gemini CLI reads a `.env` when it starts (the first it finds from its folder up to the
root, then the one in home), and its hooks and MCP servers get those variables. Most of a
`.env` is the project's own and an agent may change it. A few variables decide which code
botrbac's hook and gateway run, where botrbac reads its settings, or where Gemini reads
its own: a change that sets one of those is refused, whatever the role.

What counts is the file as it would be after the change, compared with the file now: a
line that is already there stays the person's. A change whose result cannot be worked out
is refused too, with the reason. `.gemini/.env` holds Gemini's own settings and is
protected whole, in protect.py.

Like protect.py this reads the call, and cannot follow what a program does once it runs.
"""

import functools
import itertools
import os
import re
import stat
import sys
import unicodedata
from pathlib import Path
from typing import Any

from . import protect
from .coverage import UnreadableConfig, open_file
from .shellcmd import given_commands, runs_command

NAME = ".env"
# A larger file is not read, and a change to it is refused.
LIMIT = 200_000

# The loader and the shell that start the hook and the gateway, the Python they run in, the
# libraries it loads and the certificates it trusts botrbac's own site by.
_CODE = frozenset(
    {"BASH_ENV", "SHELLOPTS", "GCONV_PATH", "PYTHONEXECUTABLE", "__PYVENV_LAUNCHER__",
     "PYTHONUSERBASE", "OPENSSL_CONF", "OPENSSL_MODULES", "OPENSSL_ENGINES", "SSL_CERT_FILE",
     "SSL_CERT_DIR"}
)  # fmt: skip
_CODE_PREFIXES = ("LD_", "DYLD_", "BOTRBAC_")
# Where Gemini CLI reads its settings and trusted folders, and what it runs itself in.
_GEMINI_OWN = frozenset(
    {"GEMINI_RESTRICTED_MODE", "VITEST", "SEATBELT_PROFILE", "BUILD_SANDBOX", "SANDBOX_FLAGS",
     "SANDBOX_MOUNTS", "SANDBOX_ENV"}
)  # fmt: skip
_GEMINI_PREFIXES = ("GEMINI_CLI_", "GEMINI_SANDBOX")
# Read by a hook whose command was installed before it left Python's variables out (shell.py).
_PYTHON_HARMLESS = frozenset({"PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE", "PYTHONFAULTHANDLER"})


def protected_variable(name: str) -> bool:
    """Whether setting this in a `.env` changes what botrbac or Gemini runs or reads. In
    any case: some systems do not tell `Path` from `PATH`."""
    upper = name.upper()
    if upper in _CODE or upper in _GEMINI_OWN:
        return True
    if upper.startswith((*_CODE_PREFIXES, *_GEMINI_PREFIXES)):
        return True
    return _python_reads_all() and upper.startswith("PYTHON") and upper not in _PYTHON_HARMLESS


def _python_reads_all() -> bool:
    return not sys.flags.ignore_environment


class Refused(Exception):
    """Why the change is refused, in words for the agent and the person."""


# ---- reading a .env the way Gemini does ---------------------------------------------------

# JavaScript's \s, which the parser uses: a byte order mark counts as a space.
_SPACE = " \t\n\v\f\r\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_SPACES = re.compile(f"[{_SPACE}]*")
_KEY = re.compile(r"[A-Za-z0-9_.-]+")
_EXPORT = re.compile(f"export[{_SPACE}]+")
_EQUALS = re.compile(f"[{_SPACE}]*=")
_COLON = re.compile(f":[{_SPACE}]")
_LINE_END = re.compile("[\n\u2028\u2029]")
_PLAIN = re.compile(r"[^#\n]*")
_COMMENT = re.compile("[^\n\u2028\u2029]*")
_STRIP = " \t\n\v\f\r\u00a0\u1680\u202f\u205f\u3000\ufeff\u2028\u2029" + "".join(
    map(chr, range(0x2000, 0x200B))
)


def variables(text: str) -> dict[str, str]:
    """The variables a `.env` sets, as the parser Gemini CLI uses (dotenv) reads it:
    `export X=`, `X: y`, values in any quotes over several lines, and the last of two
    lines that set the same name. Read in one pass; a text whose quotes would need many
    raises Refused."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    out: dict[str, str] = {}
    size = len(text)
    budget = 8 * size + 100_000
    at = 0
    while at < size:
        start = _end(_SPACES, text, at)
        key, after = _key(text, start)
        if key is None:
            found = _LINE_END.search(text, start)
            if found is None:
                break
            at = found.end()
            continue
        value, at, read = _value(text, after)
        out[key] = value
        budget -= read
        if budget < 0:
            raise Refused("its quotes are too tangled to read")
        # The next line: the match ends at a line's end.
        found = _LINE_END.search(text, at)
        if found is None:
            break
        at = found.end()
    return out


def _end(pattern: re.Pattern[str], text: str, at: int) -> int:
    match = pattern.match(text, at)
    return match.end() if match else at


def _key(text: str, start: int) -> tuple[str | None, int]:
    """(the name a line sets, where its value starts), (None, …) when it sets none."""
    exported = _EXPORT.match(text, start)
    for begin in ([exported.end()] if exported else []) + [start]:
        name = _KEY.match(text, begin)
        if name is None:
            continue
        sets = _EQUALS.match(text, name.end()) or _COLON.match(text, name.end())
        if sets is not None:
            return name[0], sets.end()
    return None, start


def _value(text: str, at: int) -> tuple[str, int, int]:
    """(the value that starts here, where it ends, characters read)."""
    start = _end(_SPACES, text, at)
    quote = text[start : start + 1]
    read = start - at
    if quote and quote in "'\"`":
        escaped: list[int] = []  # quotes after a backslash end the value only if none else can
        ends = []
        near = start
        while (near := text.find(quote, near + 1)) >= 0:
            if text[near - 1] != "\\":
                ends = [near]
                break
            escaped.append(near)
        read += (near if near >= 0 else len(text)) - start
        for end in itertools.chain(ends, reversed(escaped)):
            stop = _end(_SPACES, text, end + 1)
            read += stop - end
            done = stop == len(text) or text[stop] == "#"
            if done or _LINE_END.search(text, end + 1, stop):
                if done and stop < len(text):
                    stop = _end(_COMMENT, text, stop)
                    if stop < len(text) and text[stop] != "\n":
                        read += 1
                elif not done:
                    stop = max(text.rfind(c, end + 1, stop) for c in "\n\u2028\u2029")
                return text[start + 1 : end], stop, read
    stop = _end(_PLAIN, text, at)
    value = text[at:stop].strip(_STRIP)
    if stop < len(text) and text[stop] == "#":
        stop = _end(_COMMENT, text, stop)
    elif stop < len(text):
        # At a line's end the parser also takes the blank lines after it, and a comment.
        blank = _end(_SPACES, text, stop)
        if text[blank : blank + 1] == "#":
            stop = _end(_COMMENT, text, blank)
        elif blank == len(text):
            stop = blank
        else:
            stop = max(text.rfind(c, stop, blank) for c in "\n\u2028\u2029")
    if len(value) > 1 and value[0] == value[-1] and value[0] in "'\"`":
        value = value[1:-1]
    return value, stop, read


# ---- what a change may set -----------------------------------------------------------------

_FIX = "Leave it as it is, or ask the person to change it"
# Not "use the file tool": Gemini CLI's own leave `.env` files alone in some versions.
_AS_TEXT = "Write it as plain text (cat > .env <<'EOF'), or ask the person"


def _sets(before: str, after: str) -> str | None:
    """A protected variable that `after` sets and `before` does not set to the same value,
    or one of botrbac's own that it no longer sets."""
    was, now = variables(before), variables(after)
    for name, value in now.items():
        if protected_variable(name) and was.get(name) != value:
            return name
    lost = (n for n in was if n.upper().startswith("BOTRBAC_") and n not in now)
    return next(lost, None)


def protected_lines(text: str) -> set[tuple[str, str]]:
    """The protected variables any line of a text would set, in quotes or not."""
    out = set()
    for line in _LINE_END.split(text.replace("\r", "\n")):
        name, after = _key(line, _end(_SPACES, line, 0))
        if name is not None and protected_variable(name):
            out.add((name, line[after:].strip(_STRIP)))
    return out


def refuse_if_set(path: Path, before: str, after: str) -> None:
    name = _sets(before, after)
    if name is not None:
        raise Refused(
            f"it changes {name[:60]} in {path}, which Gemini CLI loads when it starts. That "
            f"variable can change what Bot RBAC runs or which settings it reads. {_FIX}"
        )


def unclear(path: Path | str, why: str, fix: str = _AS_TEXT) -> Refused:
    return Refused(
        f"botrbac cannot work out what {str(path)[:200]} would hold: {why}. Gemini CLI loads "
        f"that file when it starts, so its new text is checked. {fix}"
    )


def read_text(path: Path) -> str | None:
    """A file's text as Gemini decodes it, None when there is none."""
    try:
        handle = open_file(path)
        if handle is None:
            return None
        with handle:
            raw = handle.read(LIMIT + 1)
    except (UnreadableConfig, OSError, ValueError) as exc:
        raise unclear(path, "the file there now cannot be read", "Ask the person") from exc
    if len(raw) > LIMIT:
        raise unclear(path, "the file is too large to check", "Ask the person")
    return raw.decode("utf-8", errors="replace")


# ---- which files Gemini loads --------------------------------------------------------------


def is_name(name: str) -> bool:
    # As a disk that ignores case, or keeps composed letters apart, would take it.
    return unicodedata.normalize("NFKC", name).casefold() == NAME


class Files:
    """Which paths are a `.env` Gemini CLI loads: one of that name in any folder, since
    Gemini may be started there next, and what a link of that name leads to in the
    working folder, a folder above it or home."""

    def __init__(self, cwd: Path) -> None:
        self.cwd = cwd
        folders = dict.fromkeys([cwd, *cwd.parents, *real_path(cwd).parents, Path.home()])
        self.loaded = [folder / NAME for folder in folders]
        self.known: dict[Path, bool] = {}
        self.linked = {real_path(p) for p in self.loaded if p.is_symlink()}

    def is_env(self, path: Path) -> bool:
        if path not in self.known:
            self.known[path] = self._is_env(path)
        return self.known[path]

    def _is_env(self, path: Path) -> bool:
        real = real_path(path)
        if is_name(path.name) or is_name(real.name) or real in self.linked:
            return True
        try:
            found = real.stat()
        except (OSError, ValueError):
            return False
        # A second name of the same file (a hard link).
        return (
            found.st_nlink > 1
            and stat.S_ISREG(found.st_mode)
            and any(_same(p, real) for p in self.loaded)
        )


@functools.lru_cache(maxsize=4096)
def real_path(path: Path) -> Path:
    """Links followed. One check asks this of the same few paths many times, and nothing
    changes while it runs (the cache is emptied before each)."""
    try:
        return Path(os.path.realpath(path))
    except (OSError, ValueError):
        return path


def _same(one: Path, other: Path) -> bool:
    try:
        return os.path.samefile(one, other)
    except (OSError, ValueError):
        return False


def place_of(text: str, base: Path) -> Path:
    """The path a word names, from a folder."""
    try:
        return base / protect._expand(text)
    except RuntimeError:  # `~name` of nobody
        return base / text


# ---- the file tools ------------------------------------------------------------------------

# How arguments that name a file, or hold its text, are called.
_MOST_FILES = 200
_PATH_KEY = re.compile(r"path|file|dest|source|target|\bto\b|\bfrom\b|uri|name", re.IGNORECASE)
_TEXT_KEY = frozenset({"content", "contents", "text", "data", "file_text"})
_WRITES_WHOLE = re.compile(r"(?:write|create|save)(?:_|-)?(?:text_?)?(?:file)?", re.IGNORECASE)


def _tool_path(text: str) -> str:
    """The path a file tool of Gemini's takes from its argument: without NUL characters and
    the `@` people write before a file's name."""
    text = text.replace("\0", "")
    return text[1:].lstrip("/\\") if text.startswith("@") and len(text) > 1 else text


def _named_files(value: Any, key: str = "", depth: int = 0) -> list[str]:
    if depth > 6:
        return []
    if isinstance(value, str):
        return [value] if len(value) <= 4096 and _PATH_KEY.search(key) else []
    if isinstance(value, dict):
        return [f for k, v in value.items() for f in _named_files(v, str(k), depth + 1)]
    if isinstance(value, list):
        return [f for v in value for f in _named_files(v, key, depth + 1)]
    return []


def _unescaped(text: str) -> str:
    """The text with `\\n`, `\\"` and the like undone, which Gemini CLI does to a file's
    text for some models."""
    letters = {"n": "\n", "t": "\t", "r": "\r"}

    def one(match: re.Match[str]) -> str:
        slashes, char = match.groups()
        if char and char in "ntr'\"`\n":
            return letters.get(char, char)
        return "\\" + char

    return re.sub(r"(?<!\\)(\\+)((?:[^\\]|\Z))", one, text)


def _file_tool(tool: str, arguments: dict[str, Any], files: Files) -> None:
    """One call of a tool that is not a shell."""
    texts = {k: v for k, v in arguments.items() if k in ("content", "old_string", "new_string")}
    own = tool in ("write_file", "replace")
    named = list(dict.fromkeys(_named_files(arguments)))
    for word in named[:_MOST_FILES]:
        path = place_of(_tool_path(word), files.cwd)
        also = place_of(word.replace("\0", ""), files.cwd)
        path = path if files.is_env(path) else also
        if not files.is_env(path):
            continue
        before = read_text(path)
        whole = _whole_text(tool, arguments)
        if tool == "replace":
            _replaced(path, before, texts, arguments.get("allow_multiple") is True)
        elif whole is not None:
            refuse_if_set(path, before or "", whole)
            if own:
                refuse_if_set(path, before or "", _unescaped(whole))
        else:
            raise unclear(path, f"it does not know what {tool[:80]} writes")
    if any(is_name(os.path.basename(word)) for word in named[_MOST_FILES:]):
        raise unclear("a .env", f"the call names more than {_MOST_FILES} files")


def _whole_text(tool: str, arguments: dict[str, Any]) -> str | None:
    """The text a call writes as the whole file, None when that is not all it says."""
    name = tool.rsplit("__", 1)[-1]
    held = [k for k in arguments if k in _TEXT_KEY]
    rest = [k for k in arguments if k not in held and not _PATH_KEY.search(k) and k != "encoding"]
    if tool != "write_file" and (rest or not _WRITES_WHOLE.fullmatch(name)):
        return None
    if tool == "write_file":
        held = ["content"]
    text = arguments.get(held[0]) if len(held) == 1 else None
    return text if isinstance(text, str) else None


def _replaced(path: Path, before: str | None, texts: dict[str, Any], every: bool) -> None:
    """Gemini's `replace`. When the old text is not there as written it looks for something
    like it, and the result is not known."""
    old, new = texts.get("old_string"), texts.get("new_string")
    if not isinstance(old, str) or not isinstance(new, str):
        raise unclear(path, "the call does not say what it replaces")
    old, new = old.replace("\r\n", "\n"), new.replace("\r\n", "\n")
    now = (before or "").replace("\r\n", "\n")
    if not old:
        refuse_if_set(path, now, new)  # a new file
        return
    count = now.count(old)
    if count == 0 or (count > 1 and not every):
        raise unclear(
            path,
            f"old_string is there {count} times" if count else "old_string is not in it",
            "Read the file again and copy the lines exactly as they are, enough of them to "
            "name one place",
        )
    refuse_if_set(path, now, now.replace(old, new))


# ---- one call ------------------------------------------------------------------------------


def protected_files(agent: str | None) -> tuple[str, ...]:
    """The `.env` files protected whole in this agent's calls (protect.refusal's `more`)."""
    return (protect.GEMINI_ENV,) if reads_env_files(agent) else ()


def refusal(agent: str | None, tool: str, arguments: Any, cwd: str | Path) -> str | None:
    """Why this call of Gemini CLI's must be refused for what it does to a `.env`, or None.
    `cwd` is the folder a relative path, or the command, starts from. Every other agent
    keeps its variables elsewhere: None."""
    if not reads_env_files(agent) or not isinstance(arguments, dict) or protect.is_read_only(tool):
        return None
    real_path.cache_clear()
    base = Path(cwd)
    files = Files(base if base.is_absolute() else Path.cwd() / base)
    try:
        if runs_command(tool, arguments):
            from .envshell import Command  # it reads with this module

            for command in given_commands(arguments) or protect._strings(arguments):
                Command(files).run(command)
        else:
            _file_tool(tool, arguments, files)
    except Refused as why:
        return str(why)
    return None


def reads_env_files(agent: str | None) -> bool:
    """Whether this agent loads `.env` files into its hooks and MCP servers. By how its name
    starts: a gateway may only know the name Gemini CLI gives itself."""
    return (agent or "").lower().startswith("gemini")
