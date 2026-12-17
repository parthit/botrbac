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
import glob
import importlib.util
import itertools
import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any

from . import state

# Codex's, Gemini CLI's and Cursor's files that hold botrbac's hook or gateway.
OTHER_AGENT_FILES = (
    ".codex/hooks.json",
    ".codex/config.toml",
    ".gemini/settings.json",
    ".cursor/hooks.json",
    ".cursor/mcp.json",
)

# Tools that only read. They may look at protected files, but not at the login.
READ_TOOLS = frozenset(
    {"Read", "Grep", "Glob", "LS", "NotebookRead", "read_file", "read_many_files",
     "list_directory", "search_file_content", "glob"}
)  # fmt: skip
_READ_PREFIXES = ("read", "get", "list", "search", "find", "view", "glob", "grep", "stat")
# A name that starts like a read but also says it writes (`get_and_write`) is not one.
_WRITE_WORDS = ("write", "edit", "update", "create", "delete", "remove", "move", "rename",
                "set", "put", "save", "patch", "append", "replace")  # fmt: skip


def _variants(path: Path) -> set[str]:
    """How a path may be written in a command: absolute, ~/…, $HOME/…, ${HOME}/…"""
    text = str(path)
    out = {text}
    home = str(Path.home())
    if text.startswith(home + os.sep):
        rest = text[len(home) + 1 :]
        out |= {f"~/{rest}", f"$HOME/{rest}", f"${{HOME}}/{rest}"}
    return {v.lower() for v in out}


def markers() -> tuple[set[str], set[str]]:
    """(text that marks a protected file, text that marks the login). Lower case."""
    home = Path.home()
    protected = {
        # Claude Code settings anywhere (user, project, local), and its MCP server list.
        ".claude/settings.json",
        ".claude/settings.local.json",
        ".claude.json",
        # The other agents' hook files (agents.HOOK_FILES), and the ones that list the
        # gateway or can switch hooks off.
        *OTHER_AGENT_FILES,
        # botrbac's own folder, under its default name and wherever BOTRBAC_HOME puts it.
        ".config/botrbac",
        # What lets Chrome start `botrbac tab-guard host` for the Tab Guard extension: an
        # agent that rewrote it could point the extension at a program with no rules.
        "nativemessaginghosts/com.botrbac.tab_guard.json",
    }
    protected |= _variants(home / ".claude" / "settings.json")
    for name in OTHER_AGENT_FILES:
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


def _targets(cwd: Path) -> tuple[list[Path], list[Path]]:
    """(protected files and folders, the secret files), with symlinks resolved."""
    home = Path.home()
    files = [
        home / ".claude" / "settings.json",
        home / ".claude" / "settings.local.json",
        home / ".claude.json",
        cwd / ".claude" / "settings.json",
        cwd / ".claude" / "settings.local.json",
        *(base / name for base in (home, cwd) for name in OTHER_AGENT_FILES),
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
# Shell tools whose input is a command line (shellcmd.SHELL_TOOLS, by tool name).
SHELL_TOOLS = frozenset({"Bash", "shell", "run_shell_command", "exec_command", "local_shell"})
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
_LOGIN_COMMAND = re.compile(r"\bbotrbac(?:_cli)?\b[^;&|\n]*?\b(?:login|logout)\b")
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
_UNINSTALL_COMMAND = re.compile(
    r"\b(?:pip[\d.]*|pipx|uv|conda|mamba|micromamba)\b[^;&|\n]*?\b(?:uninstall|remove)\b"
    r"[^;&|\n]*?\b(?:botrbac|scoped[-_.]drive[-_.]mcp)\b"
)
# The forms that name no package and take every tool out: `pipx uninstall-all`,
# `uv tool uninstall --all`.
_UNINSTALL_ALL = re.compile(
    r"\b(?:pipx|uv)\b[^;&|\n]*?(?:\buninstall-all\b|\buninstall\b[^;&|\n]*?(?<!\S)--all\b)"
)
_REMOVE_COMMANDS = frozenset({"rm", "rmdir", "mv", "unlink", "shred", "trash", "trash-put"})
_COPY_COMMANDS = frozenset({"cp", "rsync", "scp", "ln", "install"})
# Copy commands whose -t names the destination folder (rsync's -t keeps times).
_TARGET_COMMANDS = frozenset({"cp", "ln", "install"})
_PREFIX_COMMANDS = frozenset(
    {"sudo", "doas", "command", "builtin", "env", "nice", "nohup", "time", "exec"}
)  # fmt: skip
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish", "ash"})
_FIND_ACTIONS = ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fls")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_GLOB = re.compile(r"[*?\[]")
_MAX_WORDS = 400

# (word, folder it is relative to, "look" | "sweep" | "remove" | "change"). A sweep
# only looks, but reads every file under the folder it names.
Word = tuple[str, Path, str]


def _tokens(command: str) -> list[str]:
    """Shell words, quotes removed (`'sett''ings'` is `settings`), operators apart."""
    try:
        lex = shlex.shlex(command.replace("\n", ";"), posix=True, punctuation_chars=";&|()<>")
        lex.whitespace_split = True
        lex.commenters = ""
        return list(lex)
    except ValueError:  # unbalanced quotes: the raw words
        return command.split()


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


def _shell_words(command: str, base: Path, depth: int = 0) -> list[Word]:
    """The words of a command line, each with the folder it resolves against (following
    `cd DIR` through the line) and what its command does."""
    segments: list[list[str]] = [[]]
    for tok in _tokens(command)[: _MAX_WORDS * 4]:
        if tok and set(tok) <= set(";&|()"):
            segments.append([])
        else:
            segments[-1].append(tok)
    out: list[Word] = []
    for seg in segments:
        args = list(seg)
        while args and (_ASSIGNMENT.match(args[0]) or args[0] in _PREFIX_COMMANDS):
            args.pop(0)
        if not args:
            continue
        name = os.path.basename(args[0])
        rest = args[1:]
        if name in ("cd", "pushd"):
            target = next((a for a in rest if not a.startswith("-")), None)
            if target is None:
                base = Path.home()
            else:
                found = _resolved(target, base)
                base = found if found is not None else base
        if depth < 3 and name in _SHELLS and "-c" in rest[:-1]:
            out += _shell_words(rest[rest.index("-c") + 1], base, depth + 1)
        elif depth < 3 and name == "eval":
            out += _shell_words(" ".join(rest), base, depth + 1)
        git_grep = name == "git" and "grep" in rest
        sweep = name in _SWEEP_COMMANDS or _recursive(name, args) or git_grep
        if sweep and not any(_exists(a, base) for a in _paths(name, rest)):
            out.append((".", base, "sweep"))  # `rg token`: searches the working folder
        if name in _REMOVE_COMMANDS:
            kind = "remove"
        elif name in _LOOK_COMMANDS and not any(
            t in (">", ">>") or t.startswith(_FIND_ACTIONS) for t in args
        ):
            kind = "look"
        else:
            kind = "change"
        last = max((i for i, a in enumerate(args) if not a.startswith("-")), default=0)
        # `cp -t DIR src…` (also install and ln): the destination comes first.
        dest, targets = _target_dir(args) if name in _TARGET_COMMANDS else (None, [])
        if dest is not None or targets:
            last = len(args)  # every other word is a source
        out += [(t, base, "change") for t in targets if t]
        for i, word in enumerate(args):
            # A commit message names paths without touching them, and a copy changes
            # only where it goes (`cp -r ~/.claude backup` is fine, `cp x ~/.claude` not).
            message = name == "git" and i > 0 and args[i - 1] in ("-m", "--message")
            source = name in _COPY_COMMANDS and i < last and i != dest
            out.append((word, base, "look" if message or source else kind))
            if sweep and i > 0:
                out.append((word, base, "sweep"))
        if len(out) > _MAX_WORDS:
            break
    return out[:_MAX_WORDS]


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


_AGENT_FILES = (".claude/settings.json", ".claude/settings.local.json", *OTHER_AGENT_FILES)


def _agent_file(path: Path) -> bool:
    text = path.as_posix()
    return any(text.endswith("/" + name) for name in _AGENT_FILES)


def _exists(text: str, base: Path) -> bool:
    found = _resolved(text, base)
    return found is not None and found.exists()


def _within(path: Path, target: Path) -> bool:
    return path == target or target in path.parents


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
        if name.startswith(".") and not pat.startswith("."):
            return False  # `*` does not match a leading dot
        if not fnmatch.fnmatchcase(name, pat):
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
        found = glob.iglob(pattern if os.path.isabs(pattern) else str(base / pattern))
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
    for package in ("botrbac_cli", "scoped_drive_mcp"):
        try:
            spec = importlib.util.find_spec(package)
        except (ImportError, ValueError):
            spec = None
        for folder in (spec.submodule_search_locations or []) if spec else []:
            out.add(Path(os.path.realpath(folder)))
    return sorted(out)


def _words(tool: str, raw: list[str], arguments: Any, cwd: Path) -> list[Word]:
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
    if name in SHELL_TOOLS:
        for text in short:
            out += _shell_words(text, cwd)
    out += [(w.strip("'\"<>;|&()"), cwd, "look") for t in short for w in t.split()]
    return out[: _MAX_WORDS * 2]


def _normalised(raw: list[str]) -> list[str]:
    """The text as written, as the shell reads it (quotes taken out, spaces collapsed),
    and with every quote dropped (`"disableAll""Hooks"`), all lower case."""
    out = []
    for text in raw:
        out.append(text.lower())
        if len(text) <= 100_000:
            out.append(" ".join(_tokens(text)).lower())
            out.append(" ".join(re.sub(r"[\'\"\\]", "", text).split()).lower())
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
    return lower.startswith(_READ_PREFIXES) and not any(
        w.lower().startswith(_WRITE_WORDS) for w in words[1:]
    )


def refusal(tool: str, arguments: Any, cwd: str | None = None) -> str | None:
    """Why this call must be refused, or None. `arguments` is the tool's input; `cwd`
    the agent's working folder, which relative paths are read against (the hook's own
    folder when the agent does not say)."""
    raw = _strings(arguments)
    if not raw:
        return None
    base_dir = Path(cwd) if cwd and os.path.isabs(cwd) else Path.cwd()
    texts = _normalised(raw)
    protected, login = markers()
    targets, secrets = _targets(base_dir)
    folders, broad = _folders(base_dir)
    read_only = is_read_only(tool)
    programs = [] if read_only else _program_files()
    found: str | None = None
    for word, base, kind in _words(tool, raw, arguments, base_dir):
        paths, pattern = _candidates(word, base)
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
        hit = next((p for p in paths for t in targets if _within(p, t)), None)
        if hit is None:
            # An agent's settings file under any folder, whatever the working folder is
            # (`cd .claude`, then `> settings.json`).
            hit = next((p for p in paths if _agent_file(p)), None)
        if hit is None and kind not in ("look", "sweep"):
            hit = next(
                (p for p in paths if p in folders or (kind == "remove" and p in broad)),
                None,
            )
        if hit is None and kind == "remove":
            # botrbac's own program, or a folder it is in: without it the hook cannot run.
            hit = next((p for p in paths for b in programs if _within(b, p)), None)
        if hit is None and pattern:
            hit = next((t for t in targets if _glob_matches(pattern, t)), None)
            if hit is None and kind not in ("look", "sweep"):
                hit = next((f for f in folders if _glob_matches(pattern, f)), None)
            if hit is None and kind == "remove":
                hit = next((b for b in broad if _glob_matches(pattern, b)), None)
        if hit is not None:
            found = str(hit)
    if any(m in t for t in texts for m in login):
        return "it names botrbac's login file or key, which hold its tokens"
    if read_only:
        return None
    found = next((m for t in texts for m in sorted(protected) if m in t), None) or found
    if found is None and any(_LOGIN_COMMAND.search(t) for t in texts):
        found = "botrbac login"
    if found is None and any(
        _UNINSTALL_COMMAND.search(t) or _UNINSTALL_ALL.search(t) for t in texts
    ):
        found = "uninstall botrbac"
    if found is not None:
        return (
            f"it mentions {found!r}, which Bot RBAC protects (an agent's hook or MCP "
            "settings, ~/.claude.json, botrbac's own folder or program, the folders that "
            "hold them, or switching hooks off). Ask the person to make that change"
        )
    return None
