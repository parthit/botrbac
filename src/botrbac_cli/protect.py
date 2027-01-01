"""Files an agent must not change, whatever its role.

Bot RBAC's own controls live in files on the computer: Claude Code's settings (which hold
the hook), ~/.claude.json (which lists the MCP servers, including the gateway) and
botrbac's own folder (the cached role, sessions, the login). An agent that could edit
those could switch Bot RBAC off or widen its own role, so tool calls that name them are
refused for every role. Reading is allowed, except for the login (it holds tokens) and
the terminal's signing key. A search or copy that sweeps a folder holding them (`Grep`
over ~/.config, `grep -r`, `rg`, `cp -r`, `tar`) is refused too, and so is any read tool
that gives contents back when it is handed such a folder (`read_many_files`). Uninstalling
botrbac or removing its program is refused as well: the hook cannot run without it.

This reads the tool call's text. It stops an agent that writes to these files the
ordinary way (Edit/Write, `sed -i`, `echo >`, `rm`, an MCP file tool); it cannot follow
a path the agent builds at run time (variables, base64, a script it writes elsewhere).
It guards against the agent, not the person who owns the computer.
"""

import fnmatch
import functools
import glob
import importlib.util
import itertools
import os
import re
import shlex
import shutil
import stat
import sys
import sysconfig
import tarfile
import tempfile
import zipfile
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

from . import elsewhere, envvars, state
from .gitcmd import git_command, git_config_writes, is_git_folder
from .shellcmd import OPERATOR, given_commands, names_shell, runs_command

# Codex's, Gemini CLI's and Cursor's files that hold botrbac's hook or gateway.
OTHER_AGENT_FILES = (
    ".codex/hooks.json",
    ".codex/config.toml",
    ".gemini/settings.json",
    ".cursor/hooks.json",
    ".cursor/mcp.json",
)

# Gemini CLI's own variables, which it gives to its hooks and MCP servers. Protected in
# Gemini's calls only (envfile.py has the other `.env` files it loads).
GEMINI_ENV = ".gemini/.env"

# Claude Code's project MCP servers: a server added there starts, unchecked, the next time
# the agent starts. Protected like settings.json, in the project and in home.
MCP_FILE = ".mcp.json"
# Folders whose files steer an agent: a skill can carry shell lines that run when it
# loads, an agent definition sets its own tools, a plugin brings hooks and MCP servers.
# Changing them is refused; reading them is not.
EXTENSION_FOLDERS = (
    (".claude", "skills"), (".claude", "agents"), (".claude", "commands"),
    (".claude", "hooks"), (".claude", "plugins"), (".codex", "skills"), (".codex", "agents"),
    (".gemini", "commands"), (".gemini", "extensions"), (".gemini", "agents"),
    (".gemini", "skills"), (".cursor", "commands"), (".cursor", "agents"), (".cursor", "skills"),
)  # fmt: skip

# Tools that only read. They may look at protected files, but not at the login.
READ_TOOLS = frozenset(
    {"Read", "Grep", "Glob", "LS", "NotebookRead", "read_file", "read_many_files",
     "list_directory", "search_file_content", "glob"}
)  # fmt: skip
_READ_PREFIXES = ("read", "get", "list", "search", "find", "view", "glob", "grep", "stat")
# A name that starts like a read but also says it writes (`get_and_write`) is not one.
_WRITE_WORDS = ("write", "edit", "update", "create", "delete", "remove", "move", "rename",
                "set", "put", "save", "patch", "append", "replace", "overwrite", "exec", "shell",
                "eval", "spawn", "invoke", "send", "upload", "insert", "install", "kill",
                "truncate", "modify", "trash", "deploy", "publish", "submit", "cmd", "command",
                "script")  # fmt: skip
# Whole words only: `view_run` runs something, `list_runs` and `get_callers` do not.
_WRITE_EXACT = frozenset({"run", "call", "do"})
# The same said without a break between the words (`listoverwrite`). Only words that
# do not sit inside an ordinary name (`set` is in `dataset`, `script` in `description`).
_WRITE_INSIDE = ("overwrite", "delete", "remove", "execute", "upload", "write")
# `list_and_overwrite`: a name that says it does a second thing is a read only if that
# thing is one too.
_JOINERS = frozenset({"and", "or", "then"})
_READ_SECOND = ("filter", "sort", "count", "show", "print", "summar", "format", "parse",
                "compare", "check", "valid", "display")  # fmt: skip


def _variants(path: Path) -> set[str]:
    """How a path may be written in a command: absolute, ~/…, $HOME/…, ${HOME}/…"""
    text = str(path)
    out = {text}
    home = str(Path.home())
    if text.startswith(home + os.sep):
        rest = text[len(home) + 1 :]
        out |= {f"~/{rest}", f"$HOME/{rest}", f"${{HOME}}/{rest}"}
    return {v.lower() for v in out}


def markers(more: tuple[str, ...] = ()) -> tuple[set[str], set[str]]:
    """(text that marks a protected file, text that marks the login). Lower case. `more`:
    files protected like OTHER_AGENT_FILES for this call."""
    home = Path.home()
    protected = {
        # Claude Code settings anywhere (user, project, local), and its MCP server list.
        ".claude/settings.json",
        ".claude/settings.local.json",
        ".claude.json",
        MCP_FILE,
        # The other agents' hook files (agents.HOOK_FILES), and the ones that list the
        # gateway or can switch hooks off.
        *OTHER_AGENT_FILES,
        *more,
        # botrbac's own folder, under its default name and wherever BOTRBAC_HOME puts it.
        ".config/botrbac",
        # What lets Chrome start `botrbac tab-guard host` for the Tab Guard extension: an
        # agent that rewrote it could point the extension at a program with no rules.
        "nativemessaginghosts/com.botrbac.tab_guard.json",
    }
    protected |= _variants(home / ".claude" / "settings.json")
    protected |= _variants(home / MCP_FILE)
    for name in (*OTHER_AGENT_FILES, *more):
        protected |= _variants(home / name)
    protected |= _variants(state.home())
    protected |= {
        # Switching hooks off, or taking botrbac's out, by command or by settings text.
        "disableallhooks",
        "hooks remove",
    }
    login = {"botrbac/credentials.json", "botrbac/terminal_key"}
    for path in _secret_files():
        login |= _variants(path)
    return {m.lower() for m in protected}, {m.lower() for m in login}


# Files no agent may read: the login's tokens and the key that signs the terminal's
# audit rows (identity.KEY_FILE, identity.PENDING_FILE).
SECRET_FILES = ("credentials.json", "terminal_key.json", "terminal_key.pending.json")


def _secret_files() -> list[Path]:
    return [state.home() / name for name in SECRET_FILES]


def _targets(cwd: Path, more: tuple[str, ...] = ()) -> tuple[list[Path], list[Path]]:
    """(protected files and folders, the secret files), with symlinks resolved."""
    home = Path.home()
    files = [
        home / ".claude" / "settings.json",
        home / ".claude" / "settings.local.json",
        home / ".claude.json",
        home / MCP_FILE,
        cwd / MCP_FILE,
        cwd / ".claude" / "settings.json",
        cwd / ".claude" / "settings.local.json",
        *(base / name for base in (home, cwd) for name in (*OTHER_AGENT_FILES, *more)),
        state.home(),
    ]
    return [Path(os.path.realpath(f)) for f in files], [
        Path(os.path.realpath(f)) for f in _secret_files()
    ]


def _folders(cwd_path: Path) -> tuple[set[Path], set[Path]]:
    """(folders that hold protected files, and the folders above them, which removing
    or moving would take the files along; home, the working folder and what is above
    them, which only `rm`/`mv` of the whole folder counts against)."""
    home, cwd = Path(os.path.realpath(Path.home())), Path(os.path.realpath(cwd_path))
    agent = {base / name for base in (home, cwd) for name in AGENT_FOLDERS}
    agent.add(Path(os.path.realpath(state.home())))
    broad = {home, cwd, *home.parents, *cwd.parents}
    folders = {
        p for d in agent for p in (d, *d.parents) if p not in broad
    }  # e.g. ~/.config for ~/.config/botrbac
    return folders, broad


# Agent folders under home and under the project.
AGENT_FOLDERS = (".claude", ".codex", ".gemini", ".cursor")
# Commands that only look. Anything else (or a `>` redirect) counts as a change.
_LOOK_COMMANDS = frozenset(
    {"ls", "cat", "head", "tail", "less", "more", "grep", "egrep", "fgrep", "rg", "ag",
     "stat", "file", "wc", "du", "tree", "cd", "pushd", "popd", "pwd", "readlink",
     "realpath", "diff", "cmp", "md5sum", "sha256sum", "shasum", "jq", "bat", "test",
     "[", "find", "fd", "echo", "printf", "type", "which", "mkdir", "touch"}
)  # fmt: skip
# Commands that read whole folders: a folder holding the login is refused to them.
# `find` lists names only, but its list is what `| xargs cat` reads.
_SWEEP_COMMANDS = frozenset(
    {"rg", "ag", "ack", "ack-grep", "tar", "zip", "7z", "7za", "rsync", "scp", "cpio",
     "pax", "zstd", "gzip", "bzip2", "xz", "find", "fd"}
)  # fmt: skip
# Commands that read every file under a folder only when told to recurse: their flags.
_RECURSIVE_COMMANDS = {"grep": "rR", "egrep": "rR", "fgrep": "rR", "cp": "rRa"}
# Searches whose first plain word is the pattern, not a path (`rg token`).
_PATTERN_FIRST = frozenset({"rg", "ag", "ack", "ack-grep", "grep", "egrep", "fgrep"})
# Options whose value is the pattern: then every plain word is a path.
_PATTERN_OPTIONS = frozenset({"-e", "-f", "--regexp", "--file"})
# Search options that take a separate value, which is not a path.
_VALUE_OPTIONS = frozenset(
    {"-d", "--directories", "-D", "--devices", "-m", "--max-count", "-A", "-B", "-C",
     "--context", "--after-context", "--before-context", "--label", "--include",
     "--exclude", "--exclude-dir", "--binary-files", "-g", "--glob", "-t", "--type",
     "-T", "--type-not", "-M", "--max-columns", "--max-depth", "--ignore-dir"}
)  # fmt: skip
# Logging in again (to another server or account) or out changes whose role applies
# here: only the person does that. `botrbac [global options] login`, any spelling.
# Words may be split by spaces, quotes or commas (`pty.spawn(['botrbac','login'])`).
_LOGIN_COMMAND = (r"\bbotrbac(?:_cli)?\b", r"\b(?:login|logout)\b")
_ACCEPT_KEYS_COMMAND = (r"\bbotrbac(?:_cli)?\b", r"\bhandoff\b", r"\bkeys\b", r"\baccept\b")
_ALLOW_KEYS_COMMAND = (*_ACCEPT_KEYS_COMMAND[:3], r"\ballow\b")
_SEARCH_TOOLS = frozenset({"Grep", "search_file_content", "grep", "grep_search"})
# Read tools that only give names back (`Glob`, `LS`, `list_directory`): they may look
# at a folder that holds the login. Every other read tool gives file contents back, and
# one handed a folder (Gemini CLI's `read_many_files`) reads every file under it.
_NAME_TOOLS = frozenset({"Glob", "LS", "glob", "list_directory"})
_NAME_WORDS = frozenset({"list", "glob", "ls", "stat"})
# Arguments of a read tool that are text to look for, not a path.
_TEXT_KEYS = frozenset({"pattern", "query", "regex", "regexp", "content", "text", "prompt"})
# Taking botrbac itself out with a package manager leaves the hook's command missing,
# and most agents then let every call through. `uv tool uninstall scoped-drive-mcp`,
# `pip uninstall -y botrbac`, `python -m pip uninstall …`, `pipx uninstall …`. Both names
# stay: the distribution is `botrbac` from 0.2.0, and installs made before that are still
# listed as `scoped-drive-mcp`.
_INSTALLERS = r"\b(?:pip[\d.]*|pipx|uv|conda|mamba|micromamba)\b"
_OURS = r"\b(?:botrbac|scoped[-_.]drive[-_.]mcp)\b"
_UNINSTALL_COMMAND = (_INSTALLERS, r"\b(?:uninstall|remove)\b", _OURS)
# The forms that name no package and take every tool out: `pipx uninstall-all`,
# `uv tool uninstall --all`.
_UNINSTALL_ALL = (r"\b(?:pipx|uv)\b", r"\buninstall-all\b")
_UNINSTALL_EACH = (r"\b(?:pipx|uv)\b", r"\buninstall\b", r"(?<!\S)--all\b")
# Putting botrbac in again is refused too: `--force` or a reinstall can put any program
# where the hook's command points (`uv tool install --force <other package>` replaces
# `~/.local/bin/botrbac`), and an install from elsewhere is not the code the person chose.
# `pip install -U botrbac`, `uv tool install --force git+…/botrbac`, `pipx reinstall …`.
_REINSTALL_COMMAND = (
    _INSTALLERS,
    r"\b(?:install|reinstall|upgrade|sync|add|inject|runpip|update)\b",
    _OURS,
)
# The forms that name no package: `uv tool install --force X` and `pipx install --force X`
# replace a command another tool installed (`botrbac`), and the `-all` and `--all` forms
# reinstall every tool.
_ALL_TOOLS = r"\b(?:upgrade-all|reinstall-all)\b"
_REPLACES = (r"\b(?:install|upgrade)\b", r"(?<!\S)(?:--force|-f|--reinstall|--all)(?!\S)")
_REINSTALL_ANY = (
    (r"\bpipx\b", _ALL_TOOLS),
    (r"\buv\b", r"\btool\b", _ALL_TOOLS),
    (r"\bpipx\b", *_REPLACES),
    (r"\buv\b", r"\btool\b", *_REPLACES),
)
# What each of these does, and the parts a command line must hold in that order. Read by
# _says, one command at a time: as one pattern joined by `.*?` they took a time that grew
# with the cube of the command's length, and a hook that runs out of time lets a call through.
_COMMANDS: tuple[tuple[str, tuple[tuple[str, ...], ...]], ...] = (
    ("botrbac login", (_LOGIN_COMMAND,)),
    # The person compares the words with the other person. An agent cannot, and the website
    # in the middle is exactly what the words are there to find (handoffs/known.py).
    ("botrbac handoff keys accept", (_ACCEPT_KEYS_COMMAND,)),
    # Lets agents take a computer's handoffs with nobody here: not for an agent to say.
    ("botrbac handoff keys allow", (_ALLOW_KEYS_COMMAND,)),
    ("uninstall botrbac", (_UNINSTALL_COMMAND, _UNINSTALL_ALL, _UNINSTALL_EACH)),
    ("reinstall botrbac", (_REINSTALL_COMMAND,)),
    # Named for what it is: the command may have nothing to do with botrbac.
    ("a forced or all-tools install, which can replace the botrbac program", _REINSTALL_ANY),
)
_PARTS = {part: re.compile(part) for _, forms in _COMMANDS for parts in forms for part in parts}


def _says(text: str) -> str | None:
    """Which of _COMMANDS a text holds, or None. The parts of each are looked for left to
    right within one command (between `;`, `&`, `|` and line ends), each once: the first
    place a part is found leaves the most room for the rest."""
    for what, forms in _COMMANDS:
        for parts in forms:
            if not all(_PARTS[part].search(text) for part in parts):
                continue
            for command in _COMMAND_END.split(text):
                at = 0
                for part in parts:
                    match = _PARTS[part].search(command, at)
                    if match is None:
                        break
                    at = match.end()
                else:
                    return what
    return None


_COMMAND_END = re.compile(r"[;&|\n]")
# `botrbac handoff …` moves work between people. What an agent may not type there: a yes in
# the person's place, or a file let through that they did not look at.
_HANDOFF = re.compile(r"\bbotrbac(?:_cli)?\b.*?\bhandoff\b\W+(.*)", re.DOTALL)
_HANDOFF_PERSON = re.compile(
    r"\A(?:apply|stop|decline|again)\b"
    r"|--(?:yes|allow-secret|allow-file|include-prompts|auto)\b"
)
# The one form of `again` that an agent may type, as the whole command line: the id and a note,
# in quotes or one plain word. In double quotes a variable is fine, a command is not. The website
# lets it through only while the two people run freely.
# Each text can be read in one way only (`$` takes one letter), or a long one never ends.
_HANDOFF_AGAIN = re.compile(
    r"""\s*botrbac[ \t]+handoff[ \t]+again[ \t]+[a-z0-9][\w-]*[ \t]+--note(?:=|[ \t]+)(?:"""
    r"""\w[\w.,-]*|'[^']*'|"(?:[^"\\$`]|\\.|\$\w|\$\{\w+\})*")\s*""",
    re.ASCII | re.DOTALL | re.IGNORECASE,
)
_HANDOFF_ACCEPT = re.compile(r"\Aaccept\b(?:[\s'\",\\]+([A-Za-z0-9_-]+))?")


def _handoff_refusal(text: str) -> str | None:
    """Why an agent may not run the `botrbac handoff` command in `text`, or None.

    It reads the command as text (one that the shell fills in is refused, see _unreadable).
    An alias, a script written in one call and run in the next, or a program that puts the
    words together itself, is not seen here. What stands behind it:
    these commands ask at a terminal and stop where there is none, a handoff to another person
    waits for them on the website, and nothing that comes back is run by applying it."""
    if "handoff" not in text:
        return None
    for command in _COMMAND_END.split(text):
        match = _HANDOFF.search(command)
        if match is None:
            continue
        said = match[1]
        person = _HANDOFF_PERSON.search(said)
        if person and person[0] == "again":
            return (
                "an agent sends work back only as botrbac handoff again ID --note 'TEXT', with the "
                "id written out, no other option and nothing else in the command. It goes only "
                "while both people run it freely. Otherwise the person sends it back, in their "
                "own terminal or on the website"
            )
        if person:
            return (
                f"botrbac handoff with {person[0]} is for the person: they look at what leaves "
                "or comes in and say yes, in their own terminal. Tell them the command"
            )
        accept = _HANDOFF_ACCEPT.search(said)
        if accept and "--help" not in said:
            from .handoffs.carry import agent_may_accept

            if not accept[1] or not agent_may_accept(accept[1]):
                return (
                    "an agent accepts only a sealed handoff from a computer that the person "
                    "allowed (botrbac handoff keys allow, in their own terminal): their own, or "
                    "one that accept by itself took. If this is one, run botrbac handoff show ID "
                    "first, then botrbac handoff accept ID, with the id written out right after "
                    "accept. Otherwise the person accepts it, in their own terminal"
                )
    return None


def _without_again(raw: list[str], lines: list[str], texts: list[str]) -> list[str]:
    """`texts` (of `raw` and `lines`) without a whole command that only sends work back: what is
    in its note is text."""
    if not any(_HANDOFF_AGAIN.fullmatch(text) for text in (*raw, *lines)):
        return texts
    rest = [text for text in raw if not _HANDOFF_AGAIN.fullmatch(text)]
    for line in lines:
        if not _HANDOFF_AGAIN.fullmatch(line):
            rest += _readings(line)
    return _normalised(list(dict.fromkeys(rest)))


_REMOVE_COMMANDS = frozenset({"rm", "rmdir", "mv", "unlink", "shred", "trash", "trash-put"})
_COPY_COMMANDS = frozenset({"cp", "rsync", "scp", "ln", "link", "install"})
# Commands that make a link to their sources: a link to a protected folder (made earlier
# in the same command, so the path does not exist yet when the hook reads it) would let a
# later word write through it (`ln -s ~/.claude x && cp evil x/settings.json`).
_LINK_COMMANDS = frozenset({"ln", "link"})
# Shell startup files and git's config: the shell runs a startup file before the command
# the hook checked (Codex runs `bash -lc`, Claude Code reads ~/.bashrc or ~/.zshrc when a
# session starts), and git runs programs its config names (`core.fsmonitor`, `core.pager`,
# hooks) on an allowed `git status`. Changing them is refused; reading them is not.
STARTUP_FILES = (
    ".bashrc", ".bash_profile", ".bash_login", ".bash_logout", ".profile", ".zshrc",
    ".zshenv", ".zprofile", ".zlogin", ".zlogout", ".config/fish/config.fish",
    ".config/fish/conf.d", ".config/fish/functions", ".bashrc.d", ".bash_aliases",
    ".config/gh/config.yml", ".local/share/gh/extensions", ".gitconfig",
    ".config/git/config", ".ssh/config", ".ssh/rc",
)  # fmt: skip
_ZSH_FILES = (".zshrc", ".zshenv", ".zprofile", ".zlogin", ".zlogout")
_CUSTOMIZE = frozenset({"sitecustomize", "usercustomize"})
# Copy commands whose -t names the destination folder (rsync's -t keeps times).
_TARGET_COMMANDS = frozenset({"cp", "ln", "install"})
_PREFIX_COMMANDS = frozenset(
    {"sudo", "doas", "command", "builtin", "env", "nice", "nohup", "time", "exec"}
)  # fmt: skip
# Shell words that come before a command inside a loop or a test: `do rm x` runs rm.
_KEYWORDS = frozenset({"do", "then", "else", "elif", "if", "while", "until", "!", "{"})
# Commands that write, remove or change the files they are given.
_WRITE_COMMANDS = frozenset(
    {"tee", "truncate", "dd", "chmod", "chown", "chgrp", "sponge"}
    | _REMOVE_COMMANDS
    | _COPY_COMMANDS
)
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish", "ash"})
_FIND_ACTIONS = ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fls")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# Stands for text only known when the command runs (`$X`, `$(…)`): any text, also a
# leading dot. A private-use character, so it is never a path's own.
_ANY = "\ue000"
# Starts a word that is only such text (`$X`, `"$(cat f)"`, `~/$X`): nothing in the
# command says what it names. The text as written follows it.
_UNPLACED = "\ue001"
_GLOB = re.compile(r"[*?\[\ue000]")
# Words read from a call. A command line with more is refused: what came after them would go
# unread (`echo a a a … ; rm ~/.bashrc`). The text a heredoc holds is not counted, see
# _without_heredocs. Words of other text (a file's content) after the first few are left.
_MAX_WORDS = 400
_MAX_SHELL_WORDS = 20_000
_MAX_SHELL_TEXT = 200_000
_MAX_COPIES = 100
_MAX_PATCH = 20_000_000  # bytes of a patch file read for the names in it
# Names of a patch checked one by one. Of a larger one, only those with a part that starts
# with a dot, as every agent's settings and startup file has.
_MAX_PATCH_NAMES = 2000
_MAX_GLOBS = 300
_HEREDOC_START = 8000
# `$(…)`, `bash -c` and `eval` inside each other: deeper than this is refused too.
_MAX_DEPTH = 6

# (word, folder it is relative to, "look" | "sweep" | "remove" | "change" | "run" |
# "source" | "link"). A sweep only looks, but reads every file under the folder it names.
# Four more carry a refusal, not a path: "refuse" (the word says what), "names", "long" and
# "unplaced".
# "run" (the program word), "source" (`. FILE`) and "link" (a link's source) count as a
# change everywhere except where noted.
Word = tuple[str, Path, str]


# Brace expansion: the shell turns `settings.jso{n,}` into `settings.json settings.jso`
# before it runs anything, so a path spelled with braces is checked as each name it
# becomes. A word that would become more names than this is not expanded: a shell
# command that holds one is refused (see "names" in refusal).
_BRACE_NAMES = 1024
_BRACE_WORD = 4096
_BRACE_DEPTH = 32
# Text read past `$(`, `${` and backticks that are never closed: each is read to the end of
# the command, so many of them are counted together, and too many are refused like braces.
_UNCLOSED = 2_000_000
_SEQUENCE = re.compile(
    r"(-?\d+)\.\.(-?\d+)(?:\.\.(-?\d+))?|([A-Za-z])\.\.([A-Za-z])(?:\.\.(-?\d+))?"
)


class _TooManyNames(Exception):
    """A brace expansion with more names than _BRACE_NAMES."""


def _sequence(body: str) -> list[str] | None:
    """`1..5`, `01..10..2`, `a..e`: the names a sequence stands for, None if it is not one."""
    match = _SEQUENCE.fullmatch(body)
    if match is None:
        return None
    numbers = match[1] is not None
    first, last = (int(match[1]), int(match[2])) if numbers else (ord(match[4]), ord(match[5]))
    step = abs(int(match[3 if numbers else 6] or 1)) or 1
    if abs(last - first) // step + 1 > _BRACE_NAMES:
        raise _TooManyNames
    values = range(first, last + 1, step) if first <= last else range(first, last - 1, -step)
    if not numbers:
        return [chr(v) for v in values]
    padded = any(len(t.lstrip("-")) > 1 and t.lstrip("-")[0] == "0" for t in (match[1], match[2]))
    width = max(len(match[1]), len(match[2])) if padded else 0
    return [f"{v:0{width}d}" for v in values]


def _brace_pairs(text: str, live: str) -> dict[int, tuple[int, list[int]]]:
    """Each `{` the shell reads that is closed: (where its `}` is, the commas between)."""
    out: dict[int, tuple[int, list[int]]] = {}
    opened: list[tuple[int, list[int]]] = []
    for at, char in enumerate(text):
        if live[at] != "1":
            continue
        if char == "{":
            opened.append((at, []))
        elif char == "}" and opened:
            start, commas = opened.pop()
            if commas and len(opened) > _BRACE_DEPTH:
                raise _TooManyNames
            out[start] = (at, commas)
        elif char == "," and opened:
            opened[-1][1].append(at)
    return out


def _braces(text: str, live: str) -> list[str]:
    """The words one shell word becomes by brace expansion, in the shell's order.
    `live` marks, character by character, what the shell still reads ("1") and what is
    quoted or escaped ("0"). `{a}`, `{}` and `${x}` stay as written, as in the shell."""
    pairs = _brace_pairs(text, live)
    start = 0
    while True:
        start = text.find("{", start)
        if start < 0:
            return [text]
        variable = start > 0 and text[start - 1] == "$" and live[start - 1] == "1"
        if live[start] != "1" or variable:
            start += 1
            continue
        close, commas = pairs.get(start, (-1, []))
        if close < 0:
            start += 1
            continue
        if commas:
            edges = [start, *commas, close]
            middles = []
            for a, b in zip(edges, edges[1:], strict=False):
                middles += _braces(text[a + 1 : b], live[a + 1 : b])
                if len(middles) > _BRACE_NAMES:
                    raise _TooManyNames
        else:
            whole = "0" not in live[start:close]
            sequence = _sequence(text[start + 1 : close]) if whole else None
            if sequence is None:
                start += 1
                continue
            middles = sequence
        ends = _braces(text[close + 1 :], live[close + 1 :])
        if len(middles) * len(ends) > _BRACE_NAMES:
            raise _TooManyNames
        return [text[:start] + middle + end for middle in middles for end in ends]


def _spellings(word: str) -> list[str]:
    """What a word could become by brace expansion, wherever its quotes were: for text
    another shell may read later (`bash -lc '…'`). The word itself when that is too many."""
    if "{" not in word or len(word) > _BRACE_WORD:
        return [word]
    try:
        return _braces(word, "1" * len(word))
    except (_TooManyNames, RecursionError):
        return [word]


_ANSI_ESCAPE = re.compile(
    r"\\(?:x([0-9A-Fa-f]{1,2})|u([0-9A-Fa-f]{1,4})|U([0-9A-Fa-f]{1,8})|([0-7]{1,3})|c(.)|(.))",
    re.DOTALL,
)
_ANSI_LETTERS = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n",
                 "r": "\r", "t": "\t", "v": "\v"}  # fmt: skip


def _ansi_text(body: str) -> str:
    """What bash makes of the inside of `$'…'`: `\\x63` and `\\143` are `c`."""

    def one(match: re.Match[str]) -> str:
        hexa, short, long, octal, control, other = match.groups()
        try:
            if hexa or short or long:
                return chr(int(hexa or short or long, 16))
            if octal:
                return chr(int(octal, 8) & 0xFF)
            if control:
                return chr(ord(control.upper()) ^ 0x40)
        except (ValueError, OverflowError):
            return ""
        return _ANSI_LETTERS.get(other, other)  # \\' \\" \\\\ \\? are the character itself

    return _ANSI_ESCAPE.sub(one, body).split("\0", 1)[0]


def _ansi(command: str) -> str:
    """The command with `$'…'` written as the plain quoted text it stands for
    (`botrba$'\\x63'` is `botrbac`) and `$"…"` as `"…"`. Only where the shell reads
    them: not inside other quotes."""
    if "$'" not in command and '$"' not in command:
        return command
    out: list[str] = []
    at, size = 0, len(command)
    while at < size:
        char = command[at]
        if char == "\\" and at + 1 < size:
            out.append(command[at : at + 2])
            at += 2
        elif char == "'":
            end = command.find("'", at + 1)
            end = size - 1 if end < 0 else end
            out.append(command[at : end + 1])
            at = end + 1
        elif char == '"':
            end = at + 1
            while end < size and command[end] != '"':
                end += 2 if command[end] == "\\" else 1
            out.append(command[at : end + 1])
            at = end + 1
        elif char == "$" and command[at + 1 : at + 2] == '"':
            at += 1  # $"…" is "…" (a translated string)
        elif char == "$" and command[at + 1 : at + 2] == "'":
            end = at + 2
            while end < size and command[end] != "'":
                end += 2 if command[end] == "\\" else 1
            if end >= size:
                out.append(command[at:])  # never closed: as written
                break
            out.append(shlex.quote(_ansi_text(command[at + 2 : end])) or "''")
            at = end + 1
        else:
            out.append(char)
            at += 1
    return "".join(out)


_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DECLARING = frozenset({"export", "declare", "typeset", "local", "readonly"})
_RUNTIME_TEXT = re.compile(r"[$`\ue000\ue001]")
# Variables the shell itself changes while a command runs: never read from botrbac's
# own environment.
_SHELL_SET = frozenset(
    {"HOME", "PWD", "OLDPWD", "RANDOM", "SRANDOM", "SECONDS", "EPOCHSECONDS", "LINENO", "_",
     "REPLY", "BASHPID", "OPTARG", "OPTIND", "PIPESTATUS", "FUNCNAME", "IFS"}
)  # fmt: skip
# `$(mktemp)` makes a new file under the temporary folder: never one that exists.
_MKTEMP = re.compile(r"\$\(\s*mktemp(\s+-[dq]+)*\s*\)|`\s*mktemp(\s+-[dq]+)*\s*`")


class _Known(NamedTuple):
    """What the command itself says about its variables."""

    # Set once, to fixed text (`X=c`).
    values: dict[str, str]
    # A loop's variable and the fixed words it goes through (`for f in a b`).
    lists: dict[str, list[str]]
    # Named in any other way: set twice, added to, read into, set from run-time text.
    # Only a variable the command never touches is read from botrbac's own environment.
    touched: frozenset[str]


_NOTHING_KNOWN = _Known({}, {}, frozenset())


def _assigned(tokens: list[str]) -> _Known:
    """Variables the command itself sets to fixed text, once (`X=c; tee ~/.bashr$X`),
    and loop variables over fixed words (`for f in a b; do rm "$f"; done`).
    Not one set only for a program (`X=c tee …`), set twice, added to, handed to a
    builtin by name (`read X`), or set from text only known when the command runs.
    Where in the command it is set does not count: in `tee f$X; X=c` the first `$X` is
    read as `c` although the shell has not set it yet, which only checks more."""
    values: dict[str, set[str]] = {}
    lists: dict[str, list[list[str]]] = {}
    unknown: set[str] = set()
    segments: list[list[str]] = [[]]
    for tok in tokens:
        if tok and set(tok) <= set(";&|()"):
            segments.append([])
        else:
            segments[-1].append(tok)
    for seg in segments:
        loop = len(seg) >= 3 and seg[0] == "for" and seg[2] == "in"
        if loop and _NAME.fullmatch(seg[1]):
            if any(_RUNTIME_TEXT.search(w) for w in seg[3:]):
                unknown.add(seg[1])
            else:
                lists.setdefault(seg[1], []).append(seg[3:])
            continue
        sets = [t for t in seg if _ASSIGNMENT.match(t)]
        declares = bool(seg) and seg[0] in _DECLARING
        alone = all(_ASSIGNMENT.match(t) for t in seg)
        for tok in seg:
            start = _NAME.match(tok)
            if start and (start.end() == len(tok) or tok[start.end()] in "+["):
                unknown.add(start[0])  # `read X`, `X+=c`, `X[0]=c`, `for X; do`
        for tok in sets:
            name, _, value = tok.partition("=")
            if (alone or declares) and not _RUNTIME_TEXT.search(value):
                values.setdefault(name, set()).add(value)
            else:
                unknown.add(name)
    unknown |= {n for n in values if n in lists}
    unknown |= {n for n, v in values.items() if len(v) > 1}
    unknown |= {n for n, v in lists.items() if len(v) > 1}
    return _Known(
        {n: next(iter(v)) for n, v in values.items() if n not in unknown},
        {n: v[0] for n, v in lists.items() if n not in unknown},
        frozenset(unknown | set(values) | set(lists)),
    )


def _runtime(command: str, at: int) -> tuple[int, str | None]:
    """A `$…` or backtick expansion that starts at `at`: (where it ends, the variable's
    name when it is a plain `$NAME` or `${NAME}`). (at, None) when there is none."""
    size = len(command)
    if command[at] == "`":
        end = at + 1
        while end < size and command[end] != "`":
            end += 2 if command[end] == "\\" else 1
        return (end + 1, None) if end < size else (at, None)
    after = command[at + 1 : at + 2]
    if after in ("(", "{"):
        close = ")" if after == "(" else "}"
        depth, end = 0, at + 1
        while end < size:
            if command[end] == "\\":
                end += 2
                continue
            if command[end] == after:
                depth += 1
            elif command[end] == close:
                depth -= 1
                if depth == 0:
                    inner = command[at + 2 : end]
                    plain = after == "{" and _NAME.fullmatch(inner)
                    return end + 1, inner if plain else None
            end += 1
        return at, None
    name = _NAME.match(command, at + 1)
    if name is not None:
        return name.end(), name[0]
    if after and (after.isdigit() or after in "@*#?$!-"):
        return at + 2, None
    return at, None


def _expanded(command: str, known: _Known | None = None, depth: int = 0) -> tuple[str, bool]:
    """(the command with each word's brace expansion written out, whether a word had
    too many names to write out). Quotes stay in place: only braces the shell reads
    are expanded, and a quoted script (`bash -c '…'`) is expanded when it is read.
    `$'…'` quoting is written as plain quotes first (_ansi).

    With `known` (what the command says about its variables, see _assigned), what the
    shell fills in when the command runs is written out too:
    - a variable the command sets to fixed text, or one it never touches that botrbac's
      own environment has, as its value; a loop's variable alone in a word as the
      words it goes through; `$(mktemp)` as a file in the temporary folder;
    - anything else (`$X`, `${X:-c}`, `$(…)`, backticks) as _ANY, which matches any
      text, in a word that also has text of its own (`~/.bashr$X` reads as `~/.bashr*`);
    - a word that is only such text (`$X`, `"$(cat f)"`, `~/$X`) as _UNPLACED and the
      text as written: nothing in the command says what it names.
    The command inside `$(…)` or backticks is added at the end, to be read as a
    command of its own."""
    command = _ansi(command)
    dynamic = known is not None and ("$" in command or "`" in command)
    if "{" not in command and not dynamic:
        return command, False
    out: list[str] = []
    word: list[str] = []
    live: list[str] = []
    filled: list[tuple[str, str | None]] = []  # each _ANY in this word: its text, its name
    inner: list[str] = []  # the commands inside $(…) and backticks
    quote = ""  # the quote we are inside: ' or "
    many = False
    names = 0
    unclosed = 0  # characters read past a `$(` or backtick that is never closed
    safe_mktemp = "TMPDIR" not in command
    temporary = str(Path(tempfile.gettempdir()) / "tmp.made-by-mktemp")

    def flush() -> None:
        nonlocal many, names
        if not word:
            return
        text = "".join(word)
        marks = "".join(live)
        bare = re.sub(r"['\"\\]", "", text)
        if filled and bare == _ANY and known and filled[0][1] in known.lists:
            # A loop's variable alone: each word it goes through.
            out.append(" ".join(shlex.quote(v) for v in known.lists[filled[0][1] or ""]))
            word.clear()
            live.clear()
            filled.clear()
            return
        if filled and not bare.startswith("-") and not re.sub(rf"[{_ANY}~./\s]", "", bare):
            # Only run-time text: as written, marked.
            parts = text.split(_ANY)
            texts = [f[0] for f in filled]
            written = "".join(a + b for a, b in zip(parts, [*texts, ""], strict=True))
            text = _UNPLACED + shlex.quote(written)
            marks = "0" * len(text)
        spelled = [text]
        if "{" in text and len(text) > _BRACE_WORD:
            # Too long to write out. With a brace the shell reads it could still become
            # a protected name next to a long one (`{~/.claude/settings.json,xxxx…}`).
            many = many or any(
                marks[at] == "1" and (text[at - 1 : at] != "$" or marks[at - 1 : at] != "1")
                for at in range(len(text))
                if text[at] == "{"
            )
        elif "{" in text:
            try:
                spelled = _braces(text, marks)
            except (_TooManyNames, RecursionError):  # braces nested too deep to follow
                many = True
            if len(spelled) > 1:
                names += len(spelled)  # only what braces made: a long command is fine
        out.append(" ".join(spelled))
        word.clear()
        live.clear()
        filled.clear()

    def value_of(name: str | None, written: str) -> str | None:
        """The fixed text this expansion stands for, None when only the shell knows."""
        if known is None:
            return None
        if name is None:
            return temporary if safe_mktemp and _MKTEMP.fullmatch(written) else None
        if name in known.values:
            return known.values[name]
        if name not in known.touched and name not in _SHELL_SET and name not in known.lists:
            return os.environ.get(name)
        return None

    at = 0
    while at < len(command):
        char = command[at]
        if char == "\\" and quote != "'" and at + 1 < len(command):
            word += [char, command[at + 1]]
            live += ["0", "0"]
            at += 2
            continue
        if dynamic and quote != "'" and char in "$`":
            end, name = _runtime(command, at)
            if end == at and (char == "`" or command[at + 1 : at + 2] in ("(", "{")):
                unclosed += len(command) - at
                if unclosed > _UNCLOSED:
                    return command, True
            if end > at and name != "HOME":
                written = command[at:end]
                value = value_of(name, written)
                if value is None:
                    word.append(_ANY)
                    live.append("0")
                    filled.append((written, name))
                    if written.startswith("$(") and not written.startswith("$(("):
                        inner.append(written[2:-1])
                    elif written.startswith("`"):
                        inner.append(written[1:-1])
                else:
                    if quote:
                        pieces = [re.sub(r'([\\"$`])', r"\\\1", value)]
                    else:
                        # Outside quotes the shell splits the value into words
                        # (`X="x ~/.bashrc"; tee $X` writes two files).
                        pieces = [shlex.quote(p) for p in value.split()]
                        if value[:1].isspace():
                            pieces.insert(0, "")
                        if value[-1:].isspace():
                            pieces.append("")
                    for index, piece in enumerate(pieces):
                        if index:
                            flush()
                            out.append(" ")
                        word += list(piece)
                        live += ["0"] * len(piece)
                at = end
                continue
        if quote:
            if char == quote:
                quote = ""
            word.append(char)
            live.append("0")
        elif char in "'\"":
            quote = char
            word.append(char)
            live.append("0")
        elif char in " \t\n;&|()<>":
            flush()
            out.append(char)
        else:
            word.append("?" if dynamic and char in (_ANY, _UNPLACED) else char)
            live.append("1")
        at += 1
    flush()
    if many or names > _BRACE_NAMES * 4 or len(inner) > _MAX_WORDS:
        return command, True
    if inner and depth >= _MAX_DEPTH:
        return command, True
    for script in inner:
        text, more = _expanded(script, known, depth + 1)
        many = many or more
        out.append(" ; " + text)
    return "".join(out), many


def _lex(command: str) -> list[str]:
    try:
        lex = shlex.shlex(command.replace("\n", ";"), posix=True, punctuation_chars=";&|()<>")
        lex.whitespace_split = True
        lex.commenters = ""
        return list(lex)
    except ValueError:  # unbalanced quotes: the raw words
        return command.split()


def _tokens(command: str) -> list[str]:
    """Shell words, braces expanded (`a{b,c}` is `ab ac`), quotes removed (`'sett''ings'`
    is `settings`), operators apart."""
    return _lex(_expanded(command)[0])


def _paths(name: str, rest: list[str]) -> list[str]:
    """The words of a sweep that may name a folder. A search's first plain word is its
    pattern, unless an option gave the pattern: a file named like the pattern must not
    stand in for the folder (`touch token && rg token`)."""
    plain = []
    skip = False
    for a in rest:
        if skip:
            skip = False  # an option's value (`-d recurse`, `-e token`), not a path
        elif a in _PATTERN_OPTIONS or (name in _PATTERN_FIRST and a in _VALUE_OPTIONS):
            skip = True
        elif not a.startswith("-"):
            plain.append(a)
    if name in _PATTERN_FIRST and not any(a in _PATTERN_OPTIONS for a in rest):
        return plain[1:]
    if name == "git":
        return []  # `git grep`: the repository, or the paths after `--`
    return plain


def _recursive(name: str, args: list[str]) -> bool:
    """Whether `grep`/`cp` were told to recurse (`-r`, `-R`, `-a`, `-d recurse` …)."""
    flags = set(_RECURSIVE_COMMANDS.get(name, ""))
    if not flags:
        return False
    for i, a in enumerate(args):
        if i == 0:
            continue
        if a == "--":
            return False
        if a in ("--recursive", "--dereference-recursive", "--archive") or a.startswith(
            "--directories=recurse"
        ):
            return True
        if a in ("-d", "--directories") and args[i + 1 : i + 2] == ["recurse"]:
            return True
        if a.startswith("-") and not a.startswith("--") and set(a[1:]) & flags:
            return True
    return False


def _command_args(seg: list[str]) -> list[str]:
    """A command's words without the assignments and wrappers before its program."""
    args = list(seg)
    while args and (
        _ASSIGNMENT.match(args[0]) or args[0] in _PREFIX_COMMANDS or args[0] in _KEYWORDS
    ):
        args.pop(0)
    return args


def _changes_anything(args: list[str]) -> bool:
    """Whether a command may write files: anything but the look commands (_LOOK_COMMANDS,
    `mkdir` and `touch` not counted), or a `>` redirect."""
    name = os.path.basename(args[0]) if args else ""
    looks = name in _LOOK_COMMANDS and name not in ("mkdir", "touch")
    return bool(args) and (not looks or _writes_out(args))


def _writes_out(args: list[str]) -> bool:
    """Whether a redirect in the command writes to a file (`>`, `&>`, `>|`, `<>`), not only
    to another output (`2>&1`)."""
    return any(
        ">" in t and set(t) <= set("<>&|") and not (t == ">&" and re.fullmatch(r"\d+-?|-", to))
        for t, to in itertools.zip_longest(args, args[1:], fillvalue="")
    )


def _operators_apart(tokens: list[str]) -> list[str]:
    """`;<` as `;` and `<`: a redirect stuck to a separator must not hide that a new command
    starts there."""
    out: list[str] = []
    for tok in tokens:
        out += OPERATOR.findall(tok) if tok and set(tok) <= set(";&|()<>") else [tok]
    return out


def _handed_on(command: list[str]) -> bool:
    """Whether the command may write to the files a pipe names: `… | xargs rm`, or a shell,
    whose script can do anything with them (`… | xargs sh -c 'rm "$0"'`, `… | sh`)."""
    names = [os.path.basename(a) for a in command]
    if names and names[0] in _SHELLS:
        return True
    return ("xargs" in names or "parallel" in names) and (
        any(n in _WRITE_COMMANDS or n in _SHELLS for n in names)
        or (any(n in ("sed", "perl") for n in names) and _flag(command, "i"))
    )


def _runs(
    segments: list[list[str]], base: Path, settings: tuple[str, ...]
) -> Iterator[tuple[int, list[str], Path, bool]]:
    """Each command of a line with the folder its words resolve against: (its index, its
    words, the folder, whether this is the same command once more). `cd DIR` moves the ones
    after it. A command told to work in another folder (`git -C DIR`, `tar -C DIR`) comes
    again for each such folder, without its redirects, which the shell opens in its own; one
    started by `env -C DIR` comes again there as a command of its own."""
    for index, given in enumerate(segments):
        seg = elsewhere.env_split(given)
        args = _command_args(seg)
        if not args:
            continue
        name = os.path.basename(args[0])
        if name in ("cd", "pushd"):
            target = next((a for a in args[1:] if not a.startswith("-")), None)
            if target is None:
                base = Path.home()
            else:
                found = _resolved(target, base)
                base = found if found is not None else base
        yield index, args, base, False
        runs = [(args, base)]
        moves, inner = elsewhere.unwrapped(seg, _PREFIX_COMMANDS | _KEYWORDS)
        if inner and (moves or inner != args):
            places = _moved(moves, base)
            runs.append(
                (elsewhere.without_redirects(inner) if places else inner, (places or [base])[-1])
            )
            yield index, *runs[-1], False
        for words, folder in runs:
            name = os.path.basename(words[0]) if words else ""
            if name == "git":
                git = elsewhere.git_places(words[1:], settings)
                places = _moved(git.folders, folder)
                here = (places or [folder])[-1]
                places += [t for tree in git.trees if (t := _placed(tree, here)) is not None]
                words = ["git", *git.words]
            else:
                places = _moved(elsewhere.folder_options(name, words), folder)
            for place in dict.fromkeys(places):
                if place != folder:
                    yield index, elsewhere.without_redirects(words), place, True


def _placed(text: str, base: Path) -> Path | None:
    """The folder a command is told to work in, None when only the shell knows it."""
    return None if _ANY in text or _UNPLACED in text else _resolved(text, base)


def _moved(folders: list[str], base: Path) -> list[Path]:
    """Folders each counted from the one before (`git -C a -C b`)."""
    out: list[Path] = []
    for text in folders:
        base = _placed(text, base) or base
        out.append(base)
    return out


def _tree_words(
    name: str, args: list[str], base: Path, settings: tuple[str, ...], alone: bool
) -> list[Word]:
    """What git or `patch` writes without naming it: the files a patch names when botrbac can
    read it, and otherwise the whole folder ("home", or "tree" when the command was pointed
    at it). `alone`: nothing else in the line could change the patch first."""
    if name == "patch":
        named = elsewhere.folder_options(name, args)
        places, moved, patches = _moved(named, base)[-1:] or [base], bool(named), True
        reads = places[0]
    elif name == "git":
        git = elsewhere.git_places(args[1:], settings)
        if git.command in ("add", "stage"):
            return _git_added(git, base)
        if not git.writes:
            return []
        reads = (_moved(git.folders, base) or [base])[-1]
        if any(_placed(tree, reads) is None for tree in git.trees):
            text = re.sub(rf"[{_UNPLACED}]", "", git.trees[-1]).replace(_ANY, "$…")
            return [(text, base, "unplaced")]
        places = [t for tree in git.trees if (t := _placed(tree, reads)) is not None] or [reads]
        moved, patches = git.moved, git.command in ("apply", "am")
        if patches and (under := elsewhere.git_apply_folders(git.words)):
            places, moved = [_placed(under[0], p) or p for p in places], True
    else:
        return []
    files = _patch_targets(args, [base, reads]) if patches else None
    names = list(dict.fromkeys(t for file in files or [] for t in elsewhere.tails(file)))
    if len(names) > _MAX_PATCH_NAMES:
        names = [name for name in names if re.search(r"(^|/)\.[^./]", name)]
    out = [(name, place, "change") for name in names for place in places]
    if not files or not alone:
        out += [(str(place), base, "tree" if moved else "home") for place in places]
    return out


def _git_added(git: elsewhere.GitPlaces, base: Path) -> list[Word]:
    """`git add` copies what it is given into the repository, a folder whole."""
    here = (_moved(git.folders, base) or [base])[-1]
    places = [p for tree in git.trees if (p := _placed(tree, here)) is not None]
    names = [w for w in git.words if not w.startswith("-")]
    return [(name, place, "sweep") for place in [here, *places] for name in names or ["."]]


def _patch_targets(args: list[str], folders: list[Path]) -> list[str] | None:
    """The names in the patch files a command is given, None when one cannot be read."""
    found: list[str] = []
    for word in args[1:]:
        attached = re.match(r"(?:--input=|-i)(.+)", word)
        for folder in dict.fromkeys(folders):
            path = _resolved(attached[1] if attached else word, folder)
            if path is None or not path.is_file():
                continue
            try:
                if path.stat().st_size > _MAX_PATCH:
                    return None
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None
            for name in elsewhere.patch_names(text):
                found.append(_ansi_text(name.strip('"')) if name.startswith('"') else name)
    return list(dict.fromkeys(found))


def _shell_words(
    command: str,
    base: Path,
    depth: int = 0,
    copies: list["Copy"] | None = None,
    alone: bool = True,
    settings: tuple[str, ...] = (),
) -> list[Word]:
    """The words of a command line, each with the folder it resolves against (following
    `cd DIR` through the line) and what its command does. Copies that spill a folder's
    or an archive's contents somewhere go in `copies` (_copy). `alone`: no other command
    in the line could change what they copy before they run. `settings`: what the command
    line around this one tells git by variable (elsewhere.git_settings)."""
    segments: list[list[str]] = [[]]
    piped: list[bool] = []  # whether each command's output goes to the next one
    # Twice: once to see which variables the command sets, then with those filled in.
    text, many = _expanded(command, _assigned(_lex(_expanded(command, _NOTHING_KNOWN)[0])))
    tokens = _operators_apart(_lex(text))
    if len(tokens) > _MAX_SHELL_WORDS * 2:
        return [("", base, "long")]
    for tok in tokens:
        if tok and set(tok) <= set(";&|()"):
            segments.append([])
            piped.append(tok in ("|", "|&"))
        else:
            segments[-1].append(tok)
    # A brace expansion too large to write out: nothing below can say what it names.
    out: list[Word] = [("", base, "names")] if many else []
    changes = [_changes_anything(_command_args(seg)) for seg in segments]
    piped.append(False)
    for at in reversed(range(len(segments) - 1)):
        # Handed on through any number of pipes (`echo a | sort | xargs rm`).
        piped[at] = piped[at] and (piped[at + 1] or _handed_on(segments[at + 1]))
    # Commands after a copy run after it, unless a pipe or `&` runs them alongside it.
    together = any(t in ("|", "&", "|&") for t in tokens)
    settings += elsewhere.git_settings(tokens)
    runs = _runs(segments, base, settings)
    for index, args, base, again in runs:
        others = changes[:index] + (changes[index + 1 :] if together else [])
        segment_alone = alone and not any(others)
        name = os.path.basename(args[0])
        rest = args[1:]
        if not again:
            out += _tree_words(name, args, base, settings, segment_alone and not together)
        script = None
        if name in _SHELLS and "-c" in rest[:-1]:
            script = rest[rest.index("-c") + 1]
        elif name == "eval" and rest:
            script = " ".join(rest)
        if script is not None and depth >= _MAX_DEPTH:
            out.append(("", base, "names"))
        elif script is not None:
            out += _shell_words(script, base, depth + 1, copies, segment_alone, settings)
        if copies is not None and not again:
            copies += _copy(name, args, base, segment_alone)
        out += [(w, base, "change") for w in _decompressed(name, args)]
        if name == "git":
            command_at = git_command(rest)
            if command_at is not None and rest[command_at] == "config":
                # A setting that names a program goes into .git/config or ~/.gitconfig.
                out += [(w, base, "refuse") for w in git_config_writes(rest[command_at + 1 :])]
        git_grep = name == "git" and "grep" in rest
        sweep = name in _SWEEP_COMMANDS or _recursive(name, args) or git_grep
        if sweep and not any(_exists(a, base) for a in _paths(name, rest)):
            out.append((".", base, "sweep"))  # `rg token`: searches the working folder
        if name in _REMOVE_COMMANDS:
            kind = "remove"
        elif (
            name in _LOOK_COMMANDS
            and not piped[index]
            and not _writes_out(args)
            and not any(t.startswith(_FIND_ACTIONS) for t in args)
        ):
            kind = "look"
        else:
            kind = "change"
        if kind == "change" and name in ("source", "."):
            kind = "source"  # runs the file, does not change it (`. ~/.bashrc`)
        plain = [i for i, a in enumerate(args) if i and not a.startswith("-")]
        last = max((i for i, a in enumerate(args) if not a.startswith("-")), default=0)
        # `cp -t DIR src…` (also install and ln): the destination comes first.
        dest, targets = _target_dir(args) if name in _TARGET_COMMANDS else (None, [])
        if dest is not None or targets:
            last = len(args)  # every other word is a source
        elif _links(name, args) and len(plain) == 1:
            last = len(args)  # `ln -s ~/.claude`: the link goes in the working folder
        out += [(t, base, "change") for t in targets if t]
        for i, word in enumerate(args):
            # A commit message names paths without touching them, and a copy changes
            # only where it goes (`cp -r ~/.claude backup` is fine, `cp x ~/.claude` not).
            # A link's source is the exception: what is written through the link lands
            # there.
            message = name == "git" and i > 0 and args[i - 1] in ("-m", "--message")
            source = name in _COPY_COMMANDS and i < last and i != dest
            if source and _links(name, args):
                what = "link"
            elif message or source:
                what = "look"
            elif i == 0 and kind == "change":
                what = "run"  # the program itself: running it is not changing it
            else:
                what = kind
            # `dd of=FILE`, `--output=FILE`, `--link-dest=DIR`: the value is a path too.
            name_part, eq, value = word.partition("=")
            value = value if eq and (word.startswith("-") or name_part.isalpha()) else ""
            # A write to a name only the shell knows (`tee $X`, `> "$(cat f)"`,
            # `dd of=$X`): nothing says it is not a protected file.
            nameless = word.startswith(_UNPLACED) or (
                _ANY in value and not re.sub(rf"[{_ANY}~./]", "", value)
            )
            redirected = i > 0 and ">" in args[i - 1] and set(args[i - 1]) <= set("<>&|")
            writes = name in _WRITE_COMMANDS or (
                name in ("sed", "perl") and any(re.match(r"-[a-zA-Z]*i", a) for a in rest)
            )
            # `~/.$X` handed to any command that may write, a link to it included. For the
            # programs that are not known to write, `$X` alone is everyday use.
            homely = what in ("link", "change", "remove") and re.match(
                r"['\"]?[~.]", word.lstrip(_UNPLACED)
            )
            if nameless and (
                redirected or homely or (writes and i > 0 and what in ("change", "remove"))
            ):
                out.append((word.lstrip(_UNPLACED).replace(_ANY, "$…"), base, "unplaced"))
            if not nameless or not value:
                out.append((word, base, what))
            if value and not nameless:
                out.append((value, base, what))
            if what == "change" and "=" not in word:
                out += [(w, base, what) for w in _attached(word)]
            if sweep and i > 0:
                out.append((word, base, "sweep"))
        if len(out) > _MAX_SHELL_WORDS or len(copies or ()) > _MAX_COPIES:
            return [("", base, "long")]
    return out


def _attached(word: str) -> list[str]:
    """The file names a short option may carry in its own word (`sort -o.git/config`,
    `curl -so~/.bashrc`): what is left after each letter that could be the option."""
    letters = re.match(r"-([A-Za-z]{1,6})", word)
    if letters is None or not re.search(r"[./]", word):
        return []
    return [w for i in range(2, letters.end() + 1) if (w := word[i:])]


_HEREDOC = re.compile(
    r"<<(-?)[ \t]*(?:'([A-Za-z_]\w*)'|\"([A-Za-z_]\w*)\"|([A-Za-z_]\w*))(?=[\s;|&>)]|\Z)"
)
# Quoting and arithmetic where `<<` may not start a heredoc, or that _without_heredocs would
# have to follow to know: then nothing is left out.
_HARD_TO_READ = re.compile(r"<<<|\(\(|\$\[|\$'|\$\"|\\")
_STARTS_A_SHELL = re.compile(
    r"\b(?:" + "|".join(sorted(_SHELLS)) + r"|eval|source|ssh|su|xargs|parallel|at|batch)\b"
    r"|(?:^|[\s;&|(])\.(?=\s)",
    re.MULTILINE,
)


_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")


def _commands_only(command: str) -> str:
    """The command without what is not one: comments, the text of heredocs, and line breaks
    after a backslash. A quote in the first two (`# it's`) opens nothing, but reads as if it
    did, and would hide the commands after it; `~/.bash\\` and `rc` on the next line are one
    name. Read as well as the command as written, never instead: a heredoc's text can be
    commands too (`bash <<EOF`)."""
    out: list[str] = []
    waiting: list[tuple[str, bool]] = []  # heredocs whose text starts at the next line
    quote = ""
    at, size = 0, len(command)
    while at < size:
        char = command[at]
        if quote != "'" and char == "\\" and at + 1 < size:
            if command[at + 1] != "\n":
                out.append(command[at : at + 2])
            at += 2
        elif quote:
            quote = "" if char == quote else quote
            out.append(char)
            at += 1
        elif char == "$" and command[at + 1 : at + 2] == "'":
            end = at + 2
            while end < size and command[end] != "'":
                end += 2 if command[end] == "\\" else 1
            out.append(command[at : end + 1])
            at = end + 1
        elif char == "#" and (at == 0 or command[at - 1] in " \t\n;&|()<>"):
            end = command.find("\n", at)
            at = size if end < 0 else end
        elif command.startswith("<<<", at):
            out.append("<<<")
            at += 3
        elif char == "<" and (start := _HEREDOC.match(command, at)):
            waiting.append((start[2] or start[3] or start[4], bool(start[1])))
            out.append(start[0])
            at = start.end()
        elif char == "\n" and waiting:
            for marker, tabs in waiting:
                while at < size:
                    end = command.find("\n", at + 1)
                    end = size if end < 0 else end
                    line, at = command[at + 1 : end], end
                    if (line.lstrip("\t") if tabs else line) == marker:
                        break
            waiting = []
            out.append("\n")
            at += 1
        else:
            quote = char if char in "'\"" else ""
            out.append(char)
            at += 1
    return "".join(out)


def _readings(command: str) -> list[str]:
    return list(dict.fromkeys([command, _commands_only(command)]))


def _without_heredocs(command: str) -> str:
    """A long command without the text of its heredocs (`cat > a.py <<'EOF' …`), which is a
    file's content, not commands. Only where that is certain: the line that starts the
    heredoc holds nothing but plain words and simple quotes, its text runs no `$(…)`, and
    no program in the rest would run the text. Otherwise the command as it is."""
    lines = command.split("\n")
    out: list[str] = []
    at = 0
    while at < len(lines):
        line = lines[at]
        at += 1
        out.append(line)
        if "<<" not in line:
            left_open = _QUOTED.sub("", line)
            if "'" in left_open or '"' in left_open or "`" in line or "$(" in line:
                return command  # a quote may be open over the lines that follow
            if left_open != line and ("\\" in line or "${" in line):
                return command
            continue
        if _HARD_TO_READ.search(line) or "`" in line or "$" in line or "#" in line:
            return command
        bare = _QUOTED.sub(lambda m: "q" * len(m[0]), line)
        starts = [m.start() for m in _HEREDOC.finditer(line) if bare[m.start()] == "<"]
        match = _HEREDOC.match(line, starts[0]) if len(starts) == 1 else None
        if match is None or bare.count("<<") != 1 or "'" in bare or '"' in bare:
            return command
        quoted = match[2] or match[3]
        body = at
        while at < len(lines):
            text = lines[at].lstrip("\t") if match[1] else lines[at]
            at += 1
            if text == (quoted or match[4]):
                break
        else:
            return command
        if not quoted and re.search(r"\$\(|`", "\n".join(lines[body:at])):
            return command
    left = "\n".join(out)
    return command if _STARTS_A_SHELL.search(left) else left


# ---- copies that spill a folder's or an archive's contents somewhere ------------------


# Text in a word that only the shell can fill in: a variable, a command, a file name pattern.
_IN_QUOTES = "\ue002"  # _ANY inside double quotes: it stays one word
_FILLED_IN = re.compile(rf"[$`*?\[{_ANY}{_UNPLACED}{_IN_QUOTES}]")
_BOTRBAC = re.compile(r"botrbac(?:_cli)?(?:\.exe)?")
# Programs that run the one named after them (`uv run botrbac`, `python -m botrbac_cli`).
_RUNNERS = re.compile(r"-.*|uvx?|pipx|poetry|xargs|timeout|setsid|stdbuf|ionice|python[\d.]*|py")
# These send work to somebody, and take `--yes`.
_HANDOFF_SENDS = frozenset({"create", "return"})
# Their options that take no value: the word after one stands by itself.
_HANDOFF_FLAGS = frozenset({"--read-only", "--sealed", "--not-sealed", "--follow", "--help", "-h"})


def _unreadable(command: str, depth: int = 0) -> bool:
    """Whether a `botrbac` command in a command line hides what it does: its subcommand, the
    handoff action or an option among them is filled in by the shell (`botrbac handoff $A`).
    A variable that stands for text, like a message, is fine. Aliases, functions and scripts
    written earlier are not seen."""
    if not _FILLED_IN.search(command):
        return False
    # Every variable counts as unknown, also one that botrbac's own environment has.
    known = _Known({}, {}, frozenset(re.findall(r"\$\{?(\w+)", command)))
    segments: list[list[str]] = [[]]
    for tok in _operators_apart(_lex(_quotes_marked(_expanded(command, known)[0]))):
        if tok and set(tok) <= set(";&|()"):
            segments.append([])
        else:
            segments[-1].append(tok)
    for seg in segments:
        args = _command_args(seg)
        if not args:
            continue
        name = os.path.basename(args[0])
        script = None
        if name in _SHELLS:
            # Also `bash -lc`, as Codex runs its commands.
            at = next((i for i, a in enumerate(args) if re.fullmatch(r"-[a-z]*c", a)), len(args))
            script = next(iter(args[at + 1 :]), None)
        elif name == "eval":
            script = " ".join(args[1:])
        if script and depth < _MAX_DEPTH and _unreadable(script, depth + 1):
            return True
        said = _botrbac_words(args)
        if said is not None and _hides_what(said):
            return True
    return False


def _quotes_marked(text: str) -> str:
    """What the shell fills in inside double quotes as _IN_QUOTES, outside any as _ANY."""
    out: list[str] = []
    quote, at = "", 0
    while at < len(text):
        char = text[at]
        if char == "\\" and quote != "'" and at + 1 < len(text):
            out.append(text[at : at + 2])
            at += 2
            continue
        if char == quote:
            quote = ""
        elif not quote and char in "'\"":
            quote = char
        elif not quote and char in f"$`*?[{_IN_QUOTES}":
            char = _ANY
        elif quote == '"' and char == _ANY:
            char = _IN_QUOTES
        out.append(char)
        at += 1
    return "".join(out)


def _splits(word: str) -> bool:
    """Whether the shell can make several words of it, so an option can come out of it."""
    if not word.startswith(_UNPLACED):
        return _ANY in word
    # As it was written, with its quotes (_expanded).
    quoted, at = False, 1
    while at < len(word):
        if word[at] == '"':
            quoted = not quoted
        elif word[at] in "$`":
            end, _ = _runtime(word, at)
            if not quoted:
                return True
            at = max(end, at + 1)
            continue
        at += 1
    return False


def _botrbac_words(args: list[str]) -> list[str] | None:
    """What a command gives to botrbac, or None when it does not run it."""
    program = os.path.basename(args[0]).lower()
    if _BOTRBAC.fullmatch(program):
        return args[1:]
    if match := re.match(rf"botrbac(?=[{_ANY}*?\[])", program):  # `botrbac${IFS}handoff`
        return [program[match.end() :], *args[1:]]
    if _FILLED_IN.search(program):  # `B=botrbac; $B handoff …`
        return [program, *args[1:]] if "handoff" in args[1:2] else None
    if not _RUNNERS.fullmatch(program) or (
        program in ("uv", "pipx", "poetry") and "run" not in args
    ):
        return None
    for at, word in enumerate(args):
        path = word.lower().removesuffix("/__main__.py")
        if at and _BOTRBAC.fullmatch(os.path.basename(path)):
            return args[at + 1 :]
    return None


def _hides_what(words: list[str]) -> bool:
    """Whether the shell fills in one of the words that say what botrbac does."""
    said: list[str] = []  # the subcommand, then the handoff action
    skip = False  # the word before takes this one: `--note TEXT`, `> FILE`
    after_redirect = False
    for word in words:
        redirect = bool(word) and set(word) <= set("<>")
        action = said[1] if len(said) > 1 else ""
        if len(said) < (3 if action == "keys" else 2 if said[:1] == ["handoff"] else 1):
            if _FILLED_IN.search(word) and not (skip and said):
                return True
            if not skip and not redirect and not word.startswith("-"):
                said.append(word.lower())
            skip = redirect or (not said and word.startswith("--h") and word in "--home")
            continue
        if said[0] != "handoff" or word == "--":
            return False
        option = word.startswith("-")
        # A bare one could be an option too (`handoff create --to maya $MORE`).
        may_be_option = not skip and (option or action in _HANDOFF_SENDS)
        if may_be_option and _FILLED_IN.search(word.partition("=")[0]):
            return True
        if action in _HANDOFF_SENDS and not after_redirect and _splits(word):
            return True  # `--note $X` can become `--note a --yes`; `--note "$X"` cannot
        after_redirect = redirect
        skip = redirect or (option and "=" not in word and word not in _HANDOFF_FLAGS)
    return False


class Copy(NamedTuple):
    """One copy: where it writes (`dest`), what (`sources`: words, or the archive's path),
    and how. `contents`: what is inside each source lands in `dest` (`cp -rT`, `cp -r
    src/.`, `rsync src/`, an archive); otherwise each source lands as `dest/<its name>`.
    `archive`: the sources are archives (`""` in sources: stdin, or one botrbac cannot
    list). `strip`: tar's --strip-components. `deletes`: rsync --delete. `renamed`: the
    archive when `sources` leaves it out because tar changes its names (--transform, -P).
    `absolute`: names in it may point anywhere (tar -P)."""

    dest: Path
    base: Path
    sources: list[str]
    contents: bool
    archive: bool = False
    strip: int = 0
    deletes: bool = False
    alone: bool = True
    renamed: str = ""
    absolute: bool = False


# Copy commands' options that take the next word as their value (so it is not a path).
_RSYNC_VALUES = frozenset(
    {"-e", "--rsh", "-f", "--filter", "--exclude", "--include", "--files-from",
     "--exclude-from", "--include-from", "-T", "--temp-dir", "--partial-dir", "--log-file",
     "--chmod", "--chown", "--rsync-path", "--password-file", "--port", "--compare-dest",
     "--copy-dest", "--link-dest", "--backup-dir", "--suffix", "--out-format", "-B",
     "--block-size", "-M", "--remote-option", "--max-size", "--min-size", "--timeout",
     "--bwlimit", "--usermap", "--groupmap", "--iconv", "--max-delete"}
)  # fmt: skip
_CP_VALUES = frozenset({"-S", "--suffix"})
# tar's short options that take a value (the rest of the word, or the next word).
_TAR_VALUES = "fCbTXKNgVLHI"
_ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".gz", ".xz", ".bz2", ".zst", ".lzma", ".lz", ".Z")
_DECOMPRESSORS = frozenset(
    {"gunzip", "unxz", "bunzip2", "unzstd", "unlzma", "lunzip", "uncompress"}
)
_COMPRESSORS = frozenset({"gzip", "xz", "bzip2", "zstd", "lzma", "lzip", "pigz"})
_MAX_NAMES = 20_000


def _plain_words(args: list[str], values: frozenset[str]) -> list[str]:
    """A command's words that are not options or option values."""
    out, skip = [], False
    for a in args[1:]:
        if skip:
            skip = False
        elif a in values:
            skip = True
        elif not a.startswith("-") or a == "-":
            out.append(a)
    return out


def _flag(args: list[str], letter: str, *long: str) -> bool:
    return any(a in long or (a[:1] == "-" and a[1:2] != "-" and letter in a[1:]) for a in args[1:])


def _copy(name: str, args: list[str], base: Path, alone: bool) -> list[Copy]:
    """The copies a command makes into a folder that already exists (see Copy)."""

    def into(text: str | None) -> Path | None:
        found = _resolved(text, base) if text else None
        return found if found is not None and found.is_dir() else None

    makes_folders = name == "install" and _flag(args, "d", "--directory")  # `install -d DIR`
    if name in ("cp", "install", "ln") and not makes_folders:
        dest_index, inline = _target_dir(args)
        plain = _plain_words(args, _CP_VALUES if name == "cp" else frozenset({"-m", "-o", "-g"}))
        no_target = name in ("cp", "ln") and _flag(args, "T", "--no-target-directory")
        if dest_index is not None or inline:
            dest_text = inline[-1] if inline else args[dest_index or 0]
            sources = [w for w in plain if w != dest_text]
        elif len(plain) >= 2:
            dest_text, sources = plain[-1], plain[:-1]
        elif name == "ln" and plain:
            dest_text, sources = ".", plain  # `ln -s x/.bashrc`: here, under its own name
        else:
            return []
        dest = _resolved(dest_text, base) if no_target else into(dest_text)
        if dest is None:
            return []
        dots = [w for w in sources if os.path.basename(w.rstrip("/")) in (".", "")]
        out = []
        if no_target or dots:
            out.append(Copy(dest, base, sources if no_target else dots, True, alone=alone))
        rest = [w for w in sources if w not in dots]
        if rest and not no_target:
            out.append(Copy(dest, base, rest, False, alone=alone))
        return out
    if name == "rsync":
        words = _plain_words(args, _RSYNC_VALUES)
        if len(words) < 2 or _remote(words[-1]):
            return []
        dest = into(words[-1])
        if dest is None:
            return []
        deletes = any(a.startswith("--del") for a in args[1:])
        sources = words[:-1]
        spill = [w for w in sources if w.endswith("/") or w.endswith("/.") or w == "."]
        out = [Copy(dest, base, spill or sources, bool(spill), deletes=deletes, alone=alone)]
        if spill and len(spill) < len(sources):
            out.append(Copy(dest, base, [w for w in sources if w not in spill], False, alone=alone))
        return out
    if name in ("tar", "bsdtar", "gtar"):
        return _tar(args, base, alone, into)
    if name == "unzip":
        return _unzip(args, base, alone, into)
    if name in ("7z", "7za", "7zz", "7zr"):
        plain = _plain_words(args, frozenset())
        if not plain or plain[0] not in ("x", "e"):
            return []
        out_dir = next((a[2:] for a in args[1:] if a.startswith("-o")), None)
        dest = into(out_dir) if out_dir else base
        return [Copy(dest, base, [""], True, archive=True, alone=alone)] if dest else []
    if name == "ditto":
        plain = _plain_words(args, frozenset({"--arch", "--bom"}))
        dest = into(plain[-1]) if len(plain) >= 2 else None
        if dest is None:
            return []
        if _flag(args, "x"):
            return [Copy(dest, base, [""], True, archive=True, alone=alone)]
        return [Copy(dest, base, plain[:-1], True, alone=alone)]
    if name == "cpio":
        if _flag(args, "p", "--pass-through"):
            plain = _plain_words(args, frozenset({"-D", "--directory"}))
            dest = into(plain[0]) if plain else None
        elif _flag(args, "i", "--extract"):
            values = [args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-D", "--directory")]
            dest = into(values[-1]) if values else base
        else:
            return []
        return [Copy(dest, base, [""], True, archive=True, alone=alone)] if dest else []
    return []


def _remote(word: str) -> bool:
    """`host:path` or `rsync://…`: a place on another computer."""
    head = word.split("/", 1)[0]
    return ":" in head or word.startswith("rsync://")


def _tar(args: list[str], base: Path, alone: bool, into: Any) -> list[Copy]:
    """`tar -x`: the archive, and the folders it extracts into (-C, or the working folder)."""
    extract, archive, folders, strip = False, None, [], 0
    renames = absolute = False
    words = args[1:]
    i = 0
    # Old style: the first word is a run of letters without a dash (`tar xzf a.tgz`).
    if words and not words[0].startswith("-"):
        words = ["-" + words[0], *words[1:]]
    while i < len(words):
        word = words[i]
        i += 1
        if word.startswith("--"):
            option, eq, value = word[2:].partition("=")
            if option in ("extract", "get"):
                extract = True
            elif option in ("file", "directory", "strip-components") and not eq:
                value = words[i] if i < len(words) else ""
                i += 1
            if option == "file":
                archive = value
            elif option == "directory":
                folders.append(value)
            elif option == "strip-components":
                strip = int(value) if value.isdigit() else 99
            elif option in ("transform", "xform", "absolute-names"):
                renames = True
                absolute = absolute or option == "absolute-names"
            continue
        if not word.startswith("-") or word == "-":
            continue
        letters = word[1:]
        for k, letter in enumerate(letters):
            if letter == "x":
                extract = True
            elif letter == "P" or letter == "s":
                renames = True
                absolute = absolute or letter == "P"
            if letter in _TAR_VALUES:
                value = letters[k + 1 :]
                if not value:
                    value = words[i] if i < len(words) else ""
                    i += 1
                if letter == "f":
                    archive = value
                elif letter == "C":
                    folders.append(value)
                break
    if not extract:
        return []
    listed = "" if archive in (None, "-") or _remote(archive or "") else archive or ""
    source = "" if renames else listed
    renamed = listed if renames else ""
    dests = [into(f) for f in folders] if folders else [base]
    return [
        Copy(
            d,
            base,
            [source],
            True,
            archive=True,
            strip=strip,
            alone=alone,
            renamed=renamed,
            absolute=absolute,
        )
        for d in dests
        if d is not None
    ]


def _unzip(args: list[str], base: Path, alone: bool, into: Any) -> list[Copy]:
    """`unzip FILE [-d DIR]`: the archive, and the folder it extracts into."""
    archive, folder, junk, only_reads = None, None, False, False
    i = 1
    while i < len(args):
        word = args[i]
        i += 1
        if word == "-x":
            break  # the rest names members to leave out
        if word.startswith("-d"):
            folder = word[2:] or (args[i] if i < len(args) else "")
            i += 0 if word[2:] else 1
        elif word in ("-P", "-I", "-O"):
            i += 1
        elif word.startswith("-"):
            junk = junk or "j" in word[1:]
            # -l, -v and -Z list, -t tests, -p and -c print: nothing is written.
            only_reads = only_reads or bool(set(word[1:]) & set("lvZtpc"))
        elif archive is None:
            archive = word
    if archive is None or only_reads:
        return []
    dest = into(folder) if folder else base
    if dest is None:
        return []
    return [Copy(dest, base, [archive], True, archive=True, strip=-1 if junk else 0, alone=alone)]


def _decompressed(name: str, args: list[str]) -> list[str]:
    """The files `gunzip x.gz` (or `gzip -d`, `xz -d` …) writes: each name without its
    suffix (`~/.bashrc.gz` writes `~/.bashrc`)."""
    decompress = name in _DECOMPRESSORS or (
        name in _COMPRESSORS and _flag(args, "d", "--decompress", "--uncompress")
    )
    if not decompress or _flag(args, "c", "--stdout", "--to-stdout"):
        return []
    out = []
    for word in _plain_words(args, frozenset()):
        for suffix in _ARCHIVE_SUFFIXES:
            if word.endswith(suffix) and len(word) > len(suffix):
                out.append(word[: -len(suffix)] + (".tar" if suffix == ".tgz" else ""))
                break
    return out


def _names(folder: Path) -> list[str] | None:
    """Every name under a folder, relative to it, symlinks not followed. None when there
    are more than _MAX_NAMES or the folder cannot be read."""
    out: list[str] = []
    try:
        for root, dirs, files in os.walk(folder, onerror=_raise):
            rel = os.path.relpath(root, folder)
            for entry in (*dirs, *files):
                out.append(entry if rel == "." else os.path.join(rel, entry))
            if len(out) > _MAX_NAMES:
                return None
    except OSError:
        return None
    return out


def _raise(error: OSError) -> None:
    raise error


class _Member(NamedTuple):
    """One entry of an archive. `link`: what a link in it points to, as the archive says,
    None for anything else, "" when that cannot be read. `hard`: a hard link."""

    name: str
    link: str | None = None
    hard: bool = False


def _archive_members(path: Path) -> list[_Member] | None:
    """What a tar or zip file holds, or None when botrbac cannot list it."""
    try:
        found = path.stat()
    except OSError:
        return None
    return _members_of(str(path), found.st_mtime_ns, found.st_size)


@functools.lru_cache(maxsize=8)
def _members_of(path: str, _changed: int, _size: int) -> list[_Member] | None:
    out: list[_Member] = []
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                for info in archive.infolist()[: _MAX_NAMES + 1]:
                    out.append(_Member(info.filename, _zip_link(archive, info)))
        else:
            with tarfile.open(path) as archive:
                for member in archive:
                    linked = member.issym() or member.islnk()
                    out.append(
                        _Member(member.name, member.linkname if linked else None, member.islnk())
                    )
                    if len(out) > _MAX_NAMES:
                        break
    except (OSError, tarfile.TarError, zipfile.BadZipFile, EOFError, ValueError):
        return None
    return None if len(out) > _MAX_NAMES else out


def _zip_link(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> str | None:
    """What a symlink in a zip points to (a zip keeps it as the entry's content)."""
    if not stat.S_ISLNK(info.external_attr >> 16):
        return None
    if info.file_size > 4096:
        return ""
    try:
        return os.fsdecode(archive.read(info))
    except (OSError, zipfile.BadZipFile, zlib.error, EOFError, ValueError, RuntimeError):
        return ""  # damaged, encrypted, or packed in a way this Python cannot read


def _member_parts(name: str, strip: int) -> list[str] | None:
    """Where an entry lands under the folder (after --strip-components, or flattened for
    `unzip -j`), empty when it is left out; None when its name leads out of the folder."""
    parts = [p for p in name.replace("\\", "/").split("/") if p not in ("", ".")]
    if name.startswith("/") or ".." in parts:
        return None
    return parts[-1:] if strip < 0 else parts[strip:]


def _archive_names(path: Path, strip: int) -> list[str] | None:
    """The names an archive extracts to, or None when botrbac cannot list it or a name
    could leave the folder."""
    out = []
    members = _archive_members(path)
    for member in members or []:
        parts = _member_parts(member.name, strip)
        if parts is None:
            return None
        if parts:
            out.append("/".join(parts))
    return None if members is None else out


def _through(path: str, links: dict[str, str]) -> str | None:
    """Where an absolute path leads once `links` (each link's place and target) are there
    too, one part at a time as the system reads it. None for a loop."""
    todo = path.split("/")[::-1]
    at, followed = "/", 0
    while todo:
        part = todo.pop()
        if part in ("", "."):
            continue
        if part == "..":
            at = os.path.dirname(at)
            continue
        step = os.path.join(at, part)
        target = links.get(step)
        if target is None:
            try:
                target = os.readlink(step)
            except (OSError, ValueError):
                at = step
                continue
        followed += 1
        if followed > 64:
            return None
        if target.startswith("/"):
            at = "/"
        todo += target.split("/")[::-1]
    return at


def _archive_words(copies: list[Copy]) -> list[Word]:
    """What extracting reaches outside the names _copy_refusal reads: where each link in an
    archive points (checked as `ln` would be), what is written through one, and an entry
    whose own name leads out of the folder."""
    out: dict[Word, None] = {}
    for copy in copies:
        for word in [copy.renamed] if copy.renamed else copy.sources if copy.archive else []:
            found = _resolved(word, copy.base) if word else None
            members = _archive_members(found) if found and found.is_file() else None
            if members is None:
                if copy.absolute:
                    out[word or "this archive", copy.base, "archive"] = None
                continue
            dest = str(copy.dest)
            links: dict[str, str] = {}
            places: list[str] = []
            for member in members:
                parts = _member_parts(member.name, copy.strip)
                if parts is None:
                    place = os.path.join(dest, member.name)
                elif parts:
                    place = os.path.join(dest, *parts)
                else:
                    continue
                if parts is None:
                    out[_through(place, {}) or place, copy.base, "change"] = None
                places.append(place)
                if member.link is None:
                    continue
                target = member.link
                if member.hard:
                    # Named from the top of the archive, and stripped like the names in it.
                    inside = _member_parts(target, copy.strip)
                    target = os.path.join(dest, *(inside if inside is not None else [target]))
                if not target or links.setdefault(place, target) != target:
                    out[word, copy.base, "archive"] = None  # unreadable, or two in one place
            for place in links:
                if (real := _through(place, links)) is not None:
                    out[real, copy.base, "link"] = None
            for place in places if links else []:
                above = os.path.dirname(place)
                while len(above) > len(dest) and above not in links:
                    above = os.path.dirname(above)
                if above in links and (real := _through(place, links)) is not None:
                    out[real, copy.base, "change"] = None
    return list(out)


def _git_lands(path: Path, dest: Path) -> bool:
    """A git control file (_git_control) of a repository that is already there, or of
    `dest`'s own: a copy that writes it overwrites that repository's config or hooks."""
    if not _git_control(path):
        return False
    parts = path.parts
    git = Path(*parts[: parts.index(".git") + 1])
    return git.exists() or git.parent == dest


def _copy_refusal(
    copy: Copy, guarded: list[Path], broad: set[Path], more: tuple[str, ...] = ()
) -> str | None:
    """What a copy would overwrite, or None: a name it writes that lands on a protected
    file (`guarded`, an agent's settings or extensions anywhere, a repository's git
    config). "unchecked" when it spills contents botrbac cannot list (or that another
    command in the line could change first) into a folder that holds protected files."""
    dest = copy.dest

    def bad(path: Path) -> bool:
        return (
            any(_within(path, g) for g in guarded)
            or _agent_file(path, more)
            or _extension(path)
            or _git_lands(path, dest)
        )

    def first_hit(prefix: Path, names: list[str]) -> str | None:
        return next((str(prefix / n) for n in names if bad(prefix / n)), None)

    holds = dest in broad or (dest / ".git").exists() or any(_within(g, dest) for g in guarded)
    if copy.deletes and holds:
        return "unchecked"
    unproven = False
    for word in copy.sources:
        if copy.archive:
            found = _resolved(word, copy.base) if word else None
            names = _archive_names(found, copy.strip) if found and found.is_file() else None
            if names is None:
                unproven = True
            elif hit := first_hit(dest, names):
                return hit
            continue
        paths, pattern = _candidates(word, copy.base)
        if pattern:
            # A glob's matches now, and the protected names it could match once the
            # line has run (`cp x/.* ~` copies a `.bashrc` made earlier in the line).
            paths = [p for p in paths[1:] if os.path.lexists(p)]
            firsts = {g.relative_to(dest).parts[0] for g in guarded if dest in g.parents}
            if (dest / ".git").exists():
                firsts.add(".git")
            hit = next((f for f in sorted(firsts) if _glob_matches(pattern[-1:], Path(f))), None)
            if hit is not None and not copy.contents:
                return str(dest / hit)
        if not paths:
            unproven = True
            continue
        for source in paths:
            if copy.contents:
                names = _names(source) if source.is_dir() else ([] if source.is_file() else None)
                if names is None:
                    unproven = True
                elif hit := first_hit(dest, names):
                    return hit
                continue
            # The source lands as dest/<its name>; a folder brings what is inside along.
            landing = dest / (source.name if pattern else os.path.basename(word.rstrip("/")))
            if bad(landing):
                return str(landing)
            names = _names(source) if source.is_dir() else []
            if names is None or not source.exists():
                if any(_within(g, landing) for g in guarded):
                    return str(landing)  # a folder above a protected file
            elif hit := first_hit(landing, names):
                return hit
    if holds and (copy.contents or copy.archive) and (unproven or not copy.alone):
        return "unchecked"
    return None


def _links(name: str, args: list[str]) -> bool:
    """Whether the command makes links to its sources: `ln`, `link`, `cp -s`/`-l`
    (`--symbolic-link`, `--link`), `rsync --link-dest`."""
    if name in _LINK_COMMANDS:
        return True
    for a in args[1:]:
        if a == "--":
            break
        # Short flags up to a `t`, whose value is the rest (`-rst DIR`).
        flags = set(a[1:].split("t", 1)[0]) if a[:1] == "-" and a[:2] != "--" else set()
        if name == "cp" and (a in ("--link", "--symbolic-link") or flags & {"s", "l"}):
            return True
        if name == "rsync" and a.startswith("--link-dest"):
            return True
    return False


def _target_dir(args: list[str]) -> tuple[int | None, list[str]]:
    """Where `cp`/`install`/`ln` copy to when the destination is given as an option:
    (index of the word after a bare `-t`, [values given inline]). Handles `-t DIR`,
    `-tDIR`, flags run together (`-rt DIR`, `-sftDIR`), `--target-directory DIR`,
    `--target-directory=DIR` and the abbreviations GNU accepts (`--target=DIR`)."""
    dest: int | None = None
    inline: list[str] = []
    for i, a in enumerate(args):
        if a == "--":
            break
        if a.startswith("--"):
            name, eq, value = a[2:].partition("=")
            if name and "target-directory".startswith(name):
                if eq:
                    inline.append(value)
                else:
                    dest = i + 1
        elif a.startswith("-") and len(a) > 1 and "t" in a[1:]:
            rest = a[1:]
            # Options before the t are flags; anything after it is the t's value.
            value = rest[rest.index("t") + 1 :]
            if value:
                inline.append(value)
            else:
                dest = i + 1
    return dest, inline


def _expand(text: str) -> str:
    """`~`, `$HOME` and `${HOME}` at the start, as the shell would expand them."""
    for var in ("$HOME", "${HOME}"):
        if text == var or text.startswith(var + "/"):
            text = "~" + text[len(var) :]
    return os.path.expanduser(text)


def _resolved(text: str, base: Path | None = None) -> Path | None:
    if not text or "\0" in text or "://" in text or text.startswith("-"):
        return None
    try:
        path = Path(_expand(text))
        return Path(os.path.realpath(path if path.is_absolute() else (base or Path.cwd()) / path))
    except (OSError, ValueError, RuntimeError):
        return None


_AGENT_FILES = (
    ".claude/settings.json", ".claude/settings.local.json", MCP_FILE, *OTHER_AGENT_FILES
)  # fmt: skip


def _agent_file(path: Path, more: tuple[str, ...] = ()) -> bool:
    text = path.as_posix()
    return any(text.endswith("/" + name) for name in (*_AGENT_FILES, *more))


def _extension(path: Path) -> bool:
    """Inside an agent's skills, agents, commands, hooks or plugins folder (or that folder
    itself), under any folder (EXTENSION_FOLDERS)."""
    parts = path.parts
    return any(pair in zip(parts, parts[1:], strict=False) for pair in EXTENSION_FOLDERS)


def _path_folders(cwd_path: Path) -> list[Path]:
    """Folders on PATH where a new program would run in place of an allowed one of the
    same name (`~/.local/bin/git`): ~/.local/bin and ~/bin always, and every absolute
    PATH entry under home or the working folder (but not home or that folder itself).
    Also the folders a role's program may be named from (envvars.HOME_FOLDERS), and every
    folder on PATH this user can write to without being root (Homebrew's)."""
    home, cwd = Path(os.path.realpath(Path.home())), Path(os.path.realpath(cwd_path))
    found = {home / ".local" / "bin", home / "bin", *envvars.path_folders(home)}
    root = hasattr(os, "geteuid") and os.geteuid() == 0
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        folder = Path(os.path.realpath(entry))
        if folder in (home, cwd):
            continue
        ours = _within(folder, home) or _within(folder, cwd)
        if ours or (not root and folder.is_dir() and os.access(folder, os.W_OK)):
            found.add(folder)
    return sorted(Path(os.path.realpath(f)) for f in found)


def _shadows(path: Path) -> bool:
    """A file named like a program roles usually list (`git`, `ls`), in a folder the shell
    finds programs in: with root's rights an agent could replace the one the role means."""
    return path.name in envvars.COMMON_PROGRAMS and (
        str(path.parent) in envvars.SYSTEM_FOLDERS
        or str(path.parent) in os.environ.get("PATH", "").split(os.pathsep)
    )


def _linked_programs() -> frozenset[Path]:
    """The files those programs' links end at. Paths are compared after following links, and
    a system may keep a program elsewhere: Homebrew's `git` is in its Cellar, and some
    Linux systems link `ls` to a shared coreutils. Writing to either name lands there."""
    found = set()
    for entry in {*envvars.SYSTEM_FOLDERS, *os.environ.get("PATH", "").split(os.pathsep)}:
        if not os.path.isabs(entry):
            continue
        try:
            names = envvars.COMMON_PROGRAMS.intersection(os.listdir(entry))
        except OSError:
            continue
        for name in names:
            path = os.path.join(entry, name)
            if os.path.islink(path):
                found.add(Path(os.path.realpath(path)))
    return frozenset(found)


def _exists(text: str, base: Path) -> bool:
    found = _resolved(text, base)
    return found is not None and found.exists()


def _within(path: Path, target: Path) -> bool:
    """As text: a long command asks this many thousand times, and Path.parents is slow."""
    here, there = os.path.normcase(str(path)), os.path.normcase(str(target))
    return here == there or here.startswith(there.rstrip(os.sep) + os.sep)


def _startup_files() -> list[Path]:
    """The shell startup files and git config files in this home (STARTUP_FILES), and
    where $ZDOTDIR and $XDG_CONFIG_HOME move them, with symlinks resolved."""
    home = Path.home()
    files = [home / name for name in STARTUP_FILES]
    zdotdir = os.environ.get("ZDOTDIR")
    if zdotdir and os.path.isabs(zdotdir):
        files += [Path(zdotdir) / name for name in _ZSH_FILES]
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg and os.path.isabs(xdg):
        files += [Path(xdg) / "git" / "config", Path(xdg) / "fish"]
    return [Path(os.path.realpath(f)) for f in files]


def _git_control(path: Path) -> bool:
    """A file git runs programs from, in any repository: `.git/config` (also a
    submodule's or worktree's under `.git`), anything under `.git/…/hooks`, a `.git`
    itself (a `.git` file can point git at another folder's config), or a `commondir`
    under `.git` (it moves where git takes config and hooks from to the folder it names)."""
    parts = path.parts
    if path.name == ".git":
        return True
    if ".git" not in parts:
        # A repository's folder under another name (`site.git`, `git init --bare x`).
        folder = next((p for p in path.parents if p.name == "hooks"), path).parent
        files = path.name in ("config", "config.worktree", "commondir", "hooks")
        return (files or folder != path.parent) and is_git_folder(folder)
    after = parts[parts.index(".git") + 1 :]
    # What an unfinished rebase still has to do: a line `exec x` in it runs x.
    todo = path.name.startswith("git-rebase-todo") or after[:1] == ("rebase-merge",)
    return todo or path.name in ("config", "config.worktree", "commondir") or "hooks" in after


def _program_environment() -> tuple[list[Path], list[Path], list[Path]]:
    """(folders the hook's code runs from, the virtual environment, folders Python
    imports from). The first: the program and its code (_program_files), the virtual
    environment around them (its site-packages, `.pth` files and interpreter), and the
    Python it runs on (its interpreter and standard library). Running a program from the
    virtual environment (its `pip`) is a change too. The last: every absolute folder on
    sys.path or PYTHONPATH, where a new `.pth` or `sitecustomize.py` runs code at every start."""
    trees = set(_program_files())
    venv: set[Path] = set()
    if sys.prefix != sys.base_prefix:
        venv = {Path(os.path.realpath(p)) for p in (sys.prefix, sys.exec_prefix)}
    trees |= venv
    paths = sysconfig.get_paths()
    for folder in (paths.get("stdlib"), paths.get("platstdlib"), sys.executable):
        if folder and os.path.isabs(folder):
            trees.add(Path(os.path.realpath(folder)))
    imports = {Path(os.path.realpath(p)) for p in sys.path if p and os.path.isabs(p)}
    # The hook itself ignores PYTHONPATH; the person's other Python programs do not.
    given = os.environ.get("PYTHONPATH", "").split(os.pathsep)
    imports |= {Path(os.path.realpath(p)) for p in given if p}
    return sorted(trees), sorted(venv), sorted(imports)


def _import_hook(path: Path, imports: list[Path]) -> bool:
    """A file Python runs at start from a folder on sys.path: `*.pth`, or a
    `sitecustomize`/`usercustomize` module or package."""
    for folder in imports:
        if path.parent == folder and path.suffix == ".pth":
            return True
        if path != folder and _within(path, folder):
            first = path.relative_to(folder).parts[0]
            if first.split(".", 1)[0] in _CUSTOMIZE:
                return True
    return False


def _pattern_parts(word: str, base: Path) -> list[str] | None:
    """A glob word as absolute parts, the fixed folders before the first glob resolved."""
    try:
        path = Path(_expand(word))
        parts = (path if path.is_absolute() else base / path).parts
    except (ValueError, RuntimeError):
        return None
    fixed = next((i for i, part in enumerate(parts) if _GLOB.search(part)), len(parts))
    try:
        head = Path(os.path.realpath(Path(*parts[:fixed]))).parts
    except (OSError, ValueError, RuntimeError):
        return None
    return [*head, *(p for p in parts[fixed:] if p not in ("", "."))]


def _glob_matches(parts: list[str], path: Path) -> bool:
    """Whether a glob (as parts) could name `path`, the way the shell matches."""
    names = path.parts
    if len(parts) != len(names):
        return False
    for pat, name in zip(parts, names, strict=True):
        if name.startswith(".") and not pat.startswith((".", _ANY)):
            return False  # `*` does not match a leading dot
        if not fnmatch.fnmatchcase(name, pat.replace(_ANY, "*")):
            return False
    return True


def _candidates(word: str, base: Path) -> tuple[list[Path], list[str] | None]:
    """(real paths a word names, its glob pattern as parts if it is one)."""
    one = _resolved(word, base)
    paths = [one] if one is not None else []
    if not _GLOB.search(word) or len(word) > 1024 or word.startswith("-"):
        return paths, None
    try:
        pattern = _expand(word)
        pattern = pattern if os.path.isabs(pattern) else str(base / pattern)
        # Run-time text may start with a dot, which `*` alone does not match.
        dotted = re.sub(rf"(^|/){_ANY}", r"\1.*", pattern)
        for spelled in dict.fromkeys((pattern.replace(_ANY, "*"), dotted.replace(_ANY, "*"))):
            found = glob.iglob(spelled)
            paths += [Path(os.path.realpath(p)) for p in itertools.islice(found, 50)]
    except (OSError, ValueError, RuntimeError, re.error):
        pass
    return paths, _pattern_parts(word, base)


def _path_arguments(value: Any, depth: int = 0) -> list[str]:
    """A read tool's arguments that may name a file or folder (not what it looks for)."""
    if depth > 6:
        return []
    if isinstance(value, str):
        return [value] if len(value) <= 4096 else []
    if isinstance(value, dict):
        return [
            s
            for k, v in value.items()
            if not (isinstance(v, str) and str(k).lower() in _TEXT_KEYS)
            for s in _path_arguments(v, depth + 1)
        ]
    if isinstance(value, list):
        return [s for v in value for s in _path_arguments(v, depth + 1)]
    return []


def _glob_folder(word: str, base: Path) -> str | None:
    """The folder a glob starts from (`~/.config` for `~/.config/**/*.json`)."""
    if not _GLOB.search(word) or word.startswith("-"):
        return None
    try:
        path = Path(_expand(word))
        parts = (path if path.is_absolute() else base / path).parts
    except (ValueError, RuntimeError):
        return None
    fixed = next((i for i, part in enumerate(parts) if _GLOB.search(part)), len(parts))
    return str(Path(*parts[:fixed])) if fixed else None


def _reads_contents(tool: str) -> bool:
    name = tool.rsplit("/", 1)[-1].rsplit("__", 1)[-1]
    # By its first whole word (`list_directory`, `listFiles`): `lsp_read` and
    # `status_report` are not listings.
    first = re.split(r"[_\-.]+|(?<=[a-z])(?=[A-Z])", name)[0].lower()
    return is_read_only(tool) and name not in _NAME_TOOLS and first not in _NAME_WORDS


def _program_files() -> list[Path]:
    """botrbac's own program, as the hook's command names it and where it really is, and
    the folders of the code it runs: with either gone the hook cannot start."""
    found = {shutil.which("botrbac"), sys.argv[0] if sys.argv and sys.argv[0] else None}
    out: set[Path] = set()
    for text in found:
        if text and os.path.basename(text).startswith("botrbac") and os.path.isabs(text):
            out |= {Path(os.path.abspath(text)), Path(os.path.realpath(text))}
    for package in ("botrbac_cli", "botrbac_server"):
        try:
            spec = importlib.util.find_spec(package)
        except (ImportError, ValueError):
            spec = None
        for folder in (spec.submodule_search_locations or []) if spec else []:
            out.add(Path(os.path.realpath(folder)))
    return sorted(out)


def _changes_program(
    path: Path,
    kind: str,
    programs: list[Path],
    trees: list[Path],
    venv: list[Path],
    imports: list[Path],
    broad: set[Path],
    cwd: Path,
) -> bool:
    """Whether a word that changes, removes, links or runs `path` touches the code the
    hook runs: inside one of `trees` (running botrbac itself is fine, running another
    program from its virtual environment, such as its `pip`, is not), a folder above one
    outside the working folder for a change (`cp -rT evil ~/.local/share/uv/tools`), or a
    `.pth` or `sitecustomize.py` on sys.path."""
    if kind == "run":
        ours = path in programs or path.name == "botrbac"
        return not ours and any(_within(path, v) for v in venv)
    # A name with a space below the tree is never code it runs: it is a whole command
    # line read as one path (`<venv>/bin/botrbac sync`).
    if any(_within(path, t) and not re.search(r"\s", str(path)[len(str(t)) :]) for t in trees):
        return True
    if (
        kind == "change"
        and path not in broad
        and not _within(path, cwd)  # `ruff check src` in a checkout botrbac runs from
        and any(path != t and _within(t, path) for t in trees)
    ):
        return True
    return _import_hook(path, imports)


def _holds_protected(folder: Path, pointed: bool, guarded: list[Path], cwd: Path) -> bool:
    """Whether git or `patch` may not write there without botrbac knowing which files. A
    project's own folder is everyday work, though it holds the project's agent settings; the
    home folder is not. `pointed`: the command names the folder as its work tree, so what it
    writes can come from any repository or patch."""
    home = Path(os.path.realpath(Path.home()))
    if folder == home or (folder != cwd and _within(home, folder)):
        return True
    return pointed and folder != cwd and any(_within(g, folder) for g in guarded)


def _startup_hit(path: Path, startup: list[Path], broad: set[Path]) -> bool:
    """A shell startup file or git config file (STARTUP_FILES), inside one (`conf.d`), or
    a folder above one other than home and above (`~/.config/git`)."""
    return any(_within(path, f) or (path not in broad and _within(f, path)) for f in startup)


def _words(
    tool: str, raw: list[str], arguments: Any, cwd: Path, copies: list[Copy] | None = None
) -> list[Word]:
    name = tool.rsplit("/", 1)[-1].rsplit("__", 1)[-1]
    short = [t for t in raw if len(t) <= 100_000]
    kind = "look" if is_read_only(tool) else "change"
    # Each whole argument (a path with spaces) and each word of it (a command's paths).
    # Only whole arguments and shell words count against folders: a word in an edit's
    # text is not the path being changed.
    out: list[Word] = [(t, cwd, kind) for t in short if len(t) <= 4096]
    if name in _SEARCH_TOOLS:
        # A search tool reads every file under its folder (the working folder if none).
        where = arguments if isinstance(arguments, dict) else {}
        folder = next(
            (where[k] for k in ("path", "dir_path", "directory", "dir") if where.get(k)), "."
        )
        if isinstance(folder, str):
            out.append((folder, cwd, "sweep"))
    if _reads_contents(tool):
        # Any tool that gives contents back reads every file under a folder it is
        # handed, or under the folder its glob starts from.
        for text in _path_arguments(arguments)[:_MAX_WORDS]:
            out.append((text, cwd, "sweep"))
            start = _glob_folder(text, cwd)
            if start is not None:
                out.append((start, cwd, "sweep"))
    for text in _command_lines(tool, arguments, raw):
        if len(text) > _MAX_SHELL_TEXT:
            return [("", cwd, "long")]
        found = [w for t in _readings(text) for w in _shell_words(t, cwd, copies=copies)]
        if any(kind == "long" for _, _, kind in found):
            shorter = _without_heredocs(text)
            if shorter != text:
                # The start of a heredoc's text is still read like a command's.
                first = _shell_words(text[:_HEREDOC_START], cwd, copies=copies)
                found = _shell_words(shorter, cwd, copies=copies)
                found += [w for w in first if w[2] != "long"]
        out += found
    if kind == "change":
        out += [(path, cwd, kind) for text in raw for path in _patched_files(text)]
    # A command is read whole (or refused); the words of other text only so far.
    limit = max(_MAX_WORDS * 2, len(out))
    out += [
        (name, cwd, "look")
        for t in short
        for w in t.split()
        for name in _spellings(w.strip("'\"<>;|&()"))
    ]
    return list(dict.fromkeys(out[:limit]))


# Codex's edit tool. Its input is a patch, under `command` like a shell's.
PATCH_TOOL = "apply_patch"
_PATCH_START = re.compile(r"\*\*\*\s*Begin Patch", re.IGNORECASE)
# Codex drops the spaces around a header. A changed line starts with + or -, so only a line
# the patch leaves as it is can be taken for one.
_PATCH_FILE = re.compile(
    r"^\s*\*\*\*\s*(?:(?:Add|Update|Delete)\s+File|Move\s+to)\s*:(.+)$",
    re.MULTILINE | re.IGNORECASE,
)


def _command_lines(tool: str, arguments: Any, raw: list[str]) -> list[str]:
    """The texts of the call to read as command lines: all a shell is given (and a list of
    words as the one line it runs); of any other tool that runs a command, the `command`
    alone, since the rest can be a file's text. None of a patch: `rm $OUT` in a script it
    edits is that script's."""
    if tool == PATCH_TOOL or not runs_command(tool, arguments):
        return []
    commands = given_commands(arguments)
    if not commands:
        return raw
    return list(dict.fromkeys([*raw, *commands])) if names_shell(tool) else commands


def _patched_files(text: str) -> list[str]:
    """The files a patch changes, from its headers. Codex also takes a patch through its
    shell (`apply_patch <<'EOF'`)."""
    if _PATCH_START.search(text) is None:
        return []
    return [path.strip() for path in _PATCH_FILE.findall(text)]


# Programs whose words are read as a command where a tool takes them as a list.
_OF_BOTRBAC = re.compile(rf"{_BOTRBAC.pattern}|{_INSTALLERS}|{_RUNNERS.pattern}")


def _worded(value: Any, depth: int = 0) -> list[str]:
    """The command lines in a tool's input that are given as lists of words (`["botrbac",
    "handoff", …]`, or a program and `args` beside it). Another list of strings is none."""
    if depth > 6 or not isinstance(value, dict | list):
        return []
    inner = list(value.values()) if isinstance(value, dict) else value
    lists = [[v for v in one if isinstance(v, str)] for one in inner if isinstance(one, list)]
    if isinstance(value, dict):
        names = [one for one in inner if isinstance(one, str) and not re.search(r"\s", one)]
        lists += [[name, *words] for name in names for words in lists]
    elif depth == 0:
        lists.append([v for v in value if isinstance(v, str)])
    found = []
    for words in lists:
        args = _command_args(words)
        if args and _OF_BOTRBAC.fullmatch(os.path.basename(args[0]).lower()):
            found.append(shlex.join(args))
    return found + [line for one in inner for line in _worded(one, depth + 1)]


def _normalised(raw: list[str]) -> list[str]:
    """The text as written, as the shell reads it (quotes taken out, spaces collapsed),
    and with every quote dropped (`"disableAll""Hooks"`), all lower case."""
    out = []
    for text in raw:
        out.append(text.lower())
        if len(text) <= 100_000:
            out.append(" ".join(_tokens(text)).lower())
            bare = re.sub(r"[\'\"\\]", "", text).split()
            out.append(" ".join(name for w in bare for name in _spellings(w)).lower())
    return out


def _strings(value: Any, depth: int = 0) -> list[str]:
    if depth > 6:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v, depth + 1)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v, depth + 1)]
    return []


def is_read_only(tool: str) -> bool:
    name = tool.rsplit("/", 1)[-1].rsplit("__", 1)[-1]
    if name in READ_TOOLS:
        return True
    lower = name.lower()
    words = re.split(r"[_\-.]+|(?<=[a-z])(?=[A-Z])", name)
    if not lower.startswith(_READ_PREFIXES):
        return False
    rest = [w.lower() for w in words[1:] if w]
    if any(w.startswith(_WRITE_WORDS) or w in _WRITE_EXACT for w in rest):
        return False
    for before, word in zip(rest, rest[1:], strict=False):
        if before in _JOINERS and not word.startswith((*_READ_PREFIXES, *_READ_SECOND)):
            return False
    return not any(w in lower for w in _WRITE_INSIDE)


# Files whose text nothing runs (not .txt: CMakeLists.txt is a program), and the tools
# that write them, by exact name, with the arguments that hold the text.
_PROSE = frozenset({".md", ".rst", ".adoc"})
_PROSE_EDITS = {
    "Write": frozenset({"content"}),
    "Edit": frozenset({"old_string", "new_string"}),
    "MultiEdit": frozenset({"edits"}),
}

_TOO_LONG = (
    "it is a command too long for botrbac to check. Split it into shorter commands; to write "
    "a file, use the file tool, not the shell"
)


def _without_prose(tool: str, arguments: Any, base: Path) -> Any:
    """The arguments without the text an agent's own edit tool puts in a prose file: a
    README may say `botrbac login` or `.mcp.json`, and nothing runs it. The file's path is
    still checked, and so is every other tool and every other kind of file."""
    keys = _PROSE_EDITS.get(tool)
    if keys is None or not isinstance(arguments, dict):
        return arguments
    path = arguments.get("file_path")
    real = _resolved(path, base) if isinstance(path, str) else None
    if real is None or Path(str(path)).suffix.lower() not in _PROSE or real.suffix not in _PROSE:
        return arguments
    return {k: v for k, v in arguments.items() if k not in keys}


def refusal(
    tool: str, arguments: Any, cwd: str | None = None, more: tuple[str, ...] = ()
) -> str | None:
    """Why this call must be refused, or None. `tool` is the name as the agent gives it
    (`Bash`, `mcp__server__tool`) and `arguments` its input. `cwd` is the folder relative
    paths are read against (the hook's own folder when the agent does not say). `more`: files
    of this agent's that are protected like OTHER_AGENT_FILES."""
    base_dir = Path(cwd) if cwd and os.path.isabs(cwd) else Path.cwd()
    arguments = _without_prose(tool, arguments, base_dir)
    raw = _strings(arguments)
    if not raw:
        return None
    commands = [t for line in _command_lines(tool, arguments, raw) for t in _readings(line)]
    texts = _normalised(list(dict.fromkeys([*raw, *commands])))
    protected, login = markers(more)
    targets, secrets = _targets(base_dir, more)
    folders, broad = _folders(base_dir)
    read_only = is_read_only(tool)
    programs = [] if read_only else _program_files()
    trees, venv, imports = ([], [], []) if read_only else _program_environment()
    real_cwd = Path(os.path.realpath(base_dir))
    startup = [] if read_only else _startup_files()
    on_path = [] if read_only else _path_folders(base_dir)
    linked = frozenset() if read_only else _linked_programs()
    # What a link must not point at, or above: a write through it would land there.
    guarded = [*targets, *secrets, *trees, *startup, *folders, *on_path]
    found: str | None = None
    copies: list[Copy] = []
    globs = 0
    named: dict[tuple[str, Path], tuple[list[Path], list[str] | None]] = {}
    lines = _command_lines(tool, arguments, raw)
    words = _words(tool, raw, arguments, base_dir, copies)
    for word, base, kind in [*words, *_archive_words(copies)]:
        if kind == "names":
            return (
                "it uses a brace expansion ({a,b} or {1..9}) that makes more names than "
                f"botrbac checks ({_BRACE_NAMES:,} from one word), or commands nested too "
                "deep to read (`$(…)`, `bash -c`). Write the names or commands out"
            )
        if kind == "long":
            return _TOO_LONG
        if kind == "archive":
            return (
                f"botrbac cannot tell where {word[:80]} would write: it may hold links or names "
                "that lead outside the folder it is unpacked into. Unpack an archive that is "
                "already there, without -P, or ask the person"
            )
        if kind == "unplaced":
            return (
                f"it writes to {word[:80]}, a name only known when the command runs, so "
                "botrbac cannot tell that it is not a file it protects. Write the name "
                "out, or set the variable to it in the same command"
            )
        if kind == "refuse":  # the word says what (`git config core.fsmonitor`)
            found = found or word
            continue
        # A whole command read as one path (`cat ~/.claude/skills/x`): its
        # words are checked one by one instead.
        whole_line = word in lines and bool(re.search(r"\s", word))
        if (word, base) not in named:
            named[word, base] = _candidates(word, base)
            globs += named[word, base][1] is not None
            if lines and globs > _MAX_GLOBS:
                return _TOO_LONG
        paths, pattern = named[word, base]
        if kind in ("home", "tree"):
            if paths and _holds_protected(paths[0], kind == "tree", guarded, real_cwd):
                return (
                    f"it writes files it does not name into {paths[0]}, which holds files Bot "
                    "RBAC protects (an agent's settings, shell startup files, git config, "
                    "botrbac's own files), and botrbac cannot check that none of them is "
                    "overwritten. Work in the project's own folder, or ask the person to run it"
                )
            continue
        for secret in secrets:
            if secret in paths or (pattern and _glob_matches(pattern, secret)):
                return "it names botrbac's login file or key, which hold its tokens"
            if kind == "sweep" and any(_within(secret, p) for p in paths):
                return (
                    "it searches or copies a folder that holds botrbac's login file and "
                    "key. Name a folder that does not contain botrbac's own folder"
                )
        if read_only or found is not None:
            continue
        if kind == "look" and _GLOB.search(word) and not re.search(r"\w", word):
            continue  # `.*` in a search (`grep 'def .*'`) or an edit's text names no file
        hit = next((p for p in paths for t in targets if _within(p, t)), None)
        if hit is None:
            # An agent's settings file under any folder, whatever the working folder is
            # (`cd .claude`, then `> settings.json`).
            hit = next((p for p in paths if _agent_file(p, more)), None)
        if hit is None and kind not in ("look", "sweep"):
            hit = next(
                (p for p in paths if p in folders or (kind == "remove" and p in broad)),
                None,
            )
        if hit is None and kind == "remove":
            # botrbac's own program, or a folder it is in: without it the hook cannot run.
            hit = next((p for p in paths for b in programs if _within(b, p)), None)
        if hit is None and kind not in ("look", "sweep", "source"):
            hit = next(
                (
                    p
                    for p in paths
                    if _changes_program(p, kind, programs, trees, venv, imports, broad, real_cwd)
                ),
                None,
            )
        if hit is None and kind in ("change", "remove", "link"):
            hit = next(
                (
                    p
                    for p in paths
                    if _git_control(p)
                    or _startup_hit(p, startup, broad)
                    or _shadows(p)
                    or p in linked
                    or (not whole_line and (_extension(p) or any(_within(p, d) for d in on_path)))
                ),
                None,
            )
        if hit is None and kind == "link":
            hit = next(
                (p for p in paths if p in broad or any(_within(g, p) for g in guarded)), None
            )
        if hit is None and pattern:
            hit = next((t for t in targets if _glob_matches(pattern, t)), None)
            if hit is None and kind not in ("look", "sweep"):
                hit = next((f for f in folders if _glob_matches(pattern, f)), None)
            if hit is None and kind == "remove":
                hit = next((b for b in broad if _glob_matches(pattern, b)), None)
            if hit is None and kind in ("change", "remove", "link"):
                hit = next(
                    (t for t in [*trees, *startup, *on_path] if _glob_matches(pattern, t)), None
                )
        if hit is not None:
            found = str(hit)
    if found is None and not read_only:
        # Where a copy or an archive spills a folder's contents (`cp -rT dir ~`, `rsync
        # -a dir/ ./`, `tar -x -C ~`): every name it writes counts, not only the folder.
        agents = [
            Path(os.path.realpath(b / n)) for b in (Path.home(), base_dir) for n in AGENT_FOLDERS
        ]
        landing = [*guarded, *agents, *programs]
        for copy in copies:
            hit_text = _copy_refusal(copy, landing, broad, more)
            if hit_text == "unchecked":
                return (
                    f"it copies a folder's or an archive's contents into {copy.dest}, which "
                    "holds files Bot RBAC protects (an agent's settings, shell startup files, "
                    "git config, botrbac's own files), and botrbac cannot check that none of "
                    "them is overwritten. Copy into a new folder instead (`cp -r dir .` makes "
                    "./dir), or ask the person to make that change"
                )
            if hit_text is not None:
                found = hit_text
                break
    if any(m in t for t in texts for m in login):
        return "it names botrbac's login file or key, which hold its tokens"
    if read_only:
        return None
    if worded := _worded(arguments):
        lines = list(dict.fromkeys([*lines, *worded]))
        texts = list(dict.fromkeys([*texts, *_normalised(worded)]))
    found = next((m for t in texts for m in sorted(protected) if m in t), None) or found
    if found is None:
        what = next((said for t in texts if (said := _says(t))), None)
        if what is not None:
            return (
                f"it looks like {what}. That can change botrbac's own login or "
                "program, so only the person can do it, in their own terminal"
            )
        for text in _without_again(raw, lines, texts):
            if why := _handoff_refusal(text):
                return why
        read = [text for t in lines for text in (_commands_only(t), _without_heredocs(t))]
        if any(_unreadable(text) for text in read):
            return (
                "the shell fills in a part of what this botrbac command does (a variable, $(…) "
                "or a pattern where the command, the handoff action or an option goes), so "
                "botrbac cannot read it. Write the command out. Text such as a message or a "
                "note may be a variable, in quotes"
            )
    if found is not None:
        return (
            f"it mentions {found!r}, which Bot RBAC protects (an agent's hook or MCP "
            "settings, skills, agents, commands and plugins, ~/.claude.json, botrbac's own "
            "folder or program, the folders that hold them, shell startup files, git config "
            "and settings that make git run a program, programs on PATH under your home or "
            "project, or switching hooks off). To read one of these files, use the agent's own "
            "file-reading tool. To change one, ask the person"
        )
    return None
