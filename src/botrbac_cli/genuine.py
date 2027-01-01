"""Telling botrbac's own gateway from a server that only passes as it.

Agents name an MCP tool after the server's name, so any server called `botrbac` gets the
gateway's `mcp__botrbac__` prefix, and a repository can bring one in its own files. The
hook leaves a call to the gateway only when every `botrbac` server the agent could be
using is the real one: no matter which of two files the agent prefers, one that is not
the gateway is enough to stop trusting the name.

The real one is what `add-gateway`, `wrap` and the documented `claude mcp add` write:
this Python with `-E -P -m botrbac_cli` (older ones: without `-E`, or this botrbac's
program), then `--home` with this botrbac's folder, `gateway` and maybe `--agent NAME`, and
nothing else. How far a file is believed depends on whose it is:

- **the person's own** (in their home folder, which agents may not change): botrbac may
  also be another install outside the project, and the entry may carry settings of theirs
- **the project's** (it came with the repository): only the exact entry
"""

import os
import re
import shlex
import sys
import sysconfig
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import state
from .coverage import (
    GATEWAY_FILES,
    GATEWAY_NAME,
    AgentConfig,
    UnreadableConfig,
    is_gateway,
    known_configs,
    load,
    open_file,
    parse_gateway,
    read_servers,
    table,
)

# Where the agents say which project they were started in: the folder in a hook's payload
# moves when the agent changes folder.
_PROJECT_ENV = ("CLAUDE_PROJECT_DIR", "GEMINI_PROJECT_DIR", "CURSOR_PROJECT_DIR")
# What a project's entry may hold: what botrbac or the agent's own `mcp add` writes, and
# settings that change neither the program nor what it reads.
_PLAIN_KEYS = frozenset(
    {
        *("type", "command", "args", "env", "description", "timeout", "trust", "required"),
        *("disabled", "enabled", "alwaysAllow", "autoApprove", "includeTools", "excludeTools"),
        *("enabled_tools", "disabled_tools", "startup_timeout_sec", "startup_timeout_ms"),
        "tool_timeout_sec",
    }
)
# Keys that make an entry another server, or read its settings from another file.
_ELSEWHERE_KEYS = ("url", "httpUrl", "serverUrl", "tcp", "transport", "envFile")
# Variables that change which code a program runs (PYTHONPATH, LD_PRELOAD, …).
_CODE_ENV = ("PYTHON", "LD_", "DYLD_")
_HARMLESS_ENV = frozenset(
    {"PYTHONUNBUFFERED", "PYTHONUTF8", "PYTHONIOENCODING", "PYTHONDONTWRITEBYTECODE"}
)

NOT_IT = "runs something else"
EXTRA = "has settings botrbac does not write there"
ENV = "sets variables that change which code runs"
UNSAFE_PYTHON = "is from an older botrbac and would run a project's Python files"
OTHER_PROGRAM = "runs a program that is not the botrbac installed here"
OTHER_HOME = "uses another botrbac folder"
IN_AGENT_FILE = "may start a botrbac server of its own"


# What a project may give the hook to read. The agent lets a call through when its hook is
# too slow, so more than this is a refusal, which names the file it stopped at.
MAX_FOLDERS = 200
MAX_JSON = 1_000_000  # bytes in one file
MAX_TOML = 250_000
MAX_FRONT = 100_000  # bytes of front matter; what follows it is not read
MAX_TOTAL = 8_000_000  # bytes in all, TOML counted eight times: it reads that much slower
MAX_ENTRIES = 5_000  # files and folders in the subagents' folders
MAX_SERVERS = 2_000


class Budget:
    """What is left of the limits above, for one look at a project's files."""

    def __init__(self) -> None:
        self.left = {"bytes": MAX_TOTAL, "files": MAX_ENTRIES, "servers": MAX_SERVERS}

    def spend(self, what: str, amount: int, path: Path) -> None:
        self.left[what] -= amount
        if self.left[what] < 0:
            raise UnreadableConfig(f"{path} is one too many: the project has too much to check")


@dataclass(frozen=True)
class Definition:
    """One MCP server as one file defines it."""

    config: AgentConfig
    name: str
    spec: Any
    mine: bool  # in the person's own file, not the project's
    local: bool = False  # ~/.claude.json, under `projects`


# ---- folders -------------------------------------------------------------------------


def working_folders(cwd: str | Path | None = None, roots: Iterable[Any] = ()) -> list[Path]:
    """The folders the agent works in: the call's own, the project's, this process's.
    Raises OSError when there is none."""
    given = [cwd, *roots, *(os.environ.get(name) for name in _PROJECT_ENV)]
    found = [os.path.abspath(p) for p in given if isinstance(p, str | Path) and str(p)]
    try:
        found.append(os.getcwd())
    except OSError:
        if not found:
            raise
    # As it is written and where it really is: the folders above the two can differ.
    return [Path(p) for p in dict.fromkeys(q for p in found for q in (p, os.path.realpath(p)))]


def folders_here(cwd: Path | None = None) -> list[Path]:
    """`working_folders` for a command a person runs: [] in a folder that is gone, where
    there is no project. Never for the hook, which refuses then."""
    try:
        return working_folders(cwd)
    except OSError:
        return []


def _upwards(folders: Iterable[Path]) -> list[Path]:
    return list(dict.fromkeys(p for folder in folders for p in (folder, *folder.parents)))


def _projects(folders: Iterable[Path]) -> list[Path]:
    """The folders themselves and those above them, up to the repository's top one. A
    folder that is not in a repository counts alone."""
    out: list[Path] = []
    for folder in folders:
        above = (folder, *folder.parents)
        top = next((i for i, p in enumerate(above) if (p / ".git").exists()), 0)
        out += above[: top + 1]
    return list(dict.fromkeys(out))


def _plain(path: str | Path) -> str:
    """A path for comparing: macOS ignores case, and may spell an accent in two ways."""
    return unicodedata.normalize("NFC", os.path.normpath(path)).casefold()


def _within(path: str, folder: str | Path) -> bool:
    inner, outer = _plain(path), _plain(folder)
    return inner == outer or inner.startswith(outer.rstrip("/") + "/")


def _in_project(path: str, folders: Iterable[Path]) -> bool:
    """Whether the project could have put this file there. The home folder, or one above
    it, is not a project: ~/.local/bin is in it."""
    home = str(Path.home())
    projects = [p for p in _projects(folders) if not _within(home, p)]
    return any(_within(path, p) for p in projects)


# ---- the servers defined here ----------------------------------------------------------


def definitions(folders: list[Path]) -> list[Definition]:
    """Every MCP server the agents could be using in these folders. Raises
    UnreadableConfig, naming the file, when one of them cannot be read."""
    out: list[Definition] = []
    own = _own_configs()
    for config in own:
        data = load(config)
        key = "mcp_servers" if config.kind == "codex" else "mcpServers"
        with _known_shape(config):
            found = [(table(data.get(key)), False)]
            if config.agent == "claude-code":
                here = {_plain(p) for p in [*_projects(folders), *_main_checkouts(folders)]}
                found += [
                    (table(table(project).get(key)), True)
                    for folder, project in table(data.get("projects")).items()
                    if _plain(folder) in here
                ]
        for servers, local in found:
            out += [Definition(config, n, s, True, local) for n, s in servers.items()]
    seen = {os.path.realpath(c.path) for c in own}
    home = os.path.realpath(Path.home())
    upwards = _upwards(folders)
    if len(upwards) > MAX_FOLDERS:
        raise UnreadableConfig(f"{folders[0]} is too deep to check")
    budget = Budget()
    for folder in upwards:
        for config in _project_configs(folder):
            if not os.path.lexists(config.path):
                continue
            real = os.path.realpath(config.path)
            if real not in seen:
                seen.add(real)
                out += _project_servers(config, budget)
        if os.path.realpath(folder) != home:  # the person's own subagents are theirs
            out += _agent_file_servers(folder, budget)
    return [d for d in out if d.spec is not None]


def _own_configs() -> list[AgentConfig]:
    home = Path.home()
    return list(dict.fromkeys(c for c in known_configs(home) if c.path.name != ".mcp.json"))


def is_own(path: Path) -> bool:
    return os.path.realpath(path) in {os.path.realpath(c.path) for c in _own_configs()}


def _project_configs(folder: Path) -> list[AgentConfig]:
    return [
        AgentConfig("claude-code", folder / ".mcp.json", "json"),
        AgentConfig("cursor", folder / ".cursor" / "mcp.json", "json"),
        AgentConfig("gemini", folder / ".gemini" / "settings.json", "json"),
        AgentConfig("codex", folder / ".codex" / "config.toml", "codex"),
    ]


class _known_shape:
    """A part of the file that is not a table where one belongs: UnreadableConfig."""

    def __init__(self, config: AgentConfig):
        self.config = config

    def __enter__(self) -> None:
        return None

    def __exit__(self, kind: Any, exc: Any, trace: Any) -> None:
        if isinstance(exc, TypeError):
            raise UnreadableConfig(f"{self.config.path} has a shape botrbac does not know") from exc


def _project_servers(config: AgentConfig, budget: Budget) -> list[Definition]:
    """The servers in a project's file. A list of servers counts wherever it stands in the
    file: one that the agent does not read there can only make the answer no."""
    json_file = config.kind == "json"
    try:
        size = config.path.stat().st_size * (1 if json_file else 8)
    except OSError:
        size = 0  # not there, or load says what is wrong
    budget.spend("bytes", size, config.path)
    data = load(config, MAX_JSON if json_file else MAX_TOML)
    with _known_shape(config):
        if config.kind == "json":
            for project in table(data.get("projects")).values():
                table(project)
        out = [
            Definition(config, name, spec, False)
            for servers in _server_tables(data)
            for name, spec in servers.items()
        ]
        budget.spend("servers", len(out), config.path)
        if config.kind == "codex":
            # A role's own settings file, which may lie anywhere in the project.
            for role in table(data.get("agents")).values():
                named = role.get("config_file") if isinstance(role, dict) else None
                if isinstance(named, str):
                    path = config.path.parent / named
                    budget.spend("files", 1, path)
                    out += _project_servers(AgentConfig("codex", path, "role"), budget)
    return out


def _server_tables(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        for key, inner in value.items():
            if key in ("mcpServers", "mcp_servers"):
                yield table(inner)
            yield from _server_tables(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _server_tables(inner)


def _agent_file_servers(folder: Path, budget: Budget) -> Iterator[Definition]:
    """Servers in the project's own subagents: Markdown files whose front matter may hold
    `mcpServers` (Claude Code, Gemini CLI, Cursor), or TOML files (Codex)."""
    for agent, name in (("claude-code", ".claude"), ("gemini", ".gemini"), ("cursor", ".cursor")):
        for path in _files(folder / name / "agents", ".md", budget):
            front = _front_matter(path, budget)
            if front and names_gateway(front):
                yield Definition(AgentConfig(agent, path, "agent"), GATEWAY_NAME, {}, False)
    for path in _files(folder / ".codex" / "agents", ".toml", budget):
        yield from _project_servers(AgentConfig("codex", path, "role"), budget)


def _files(folder: Path, suffix: str, budget: Budget) -> Iterator[Path]:
    """The files under a folder with this ending, links followed, as the agents do."""
    seen: set[str] = set()
    todo = [folder]
    while todo:
        base = todo.pop()
        real = os.path.realpath(base)
        if real in seen:  # a link back to a folder above
            continue
        seen.add(real)
        try:
            with os.scandir(base) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    budget.spend("files", 1, path)
                    # Not entry.is_dir(): it raises for a link to itself, which would hide
                    # the entries after it.
                    if os.path.isdir(path):
                        todo.append(path)
                    elif entry.name.lower().endswith(suffix):
                        yield path
        except OSError:
            continue  # not there, or closed to the agent too


def _front_matter(path: Path, budget: Budget) -> str:
    """The YAML at the top of a Markdown file, "" when it has none."""
    handle = open_file(path)
    if handle is None:
        return ""
    lines: list[bytes] = []
    size = 0
    try:
        with handle:
            while line := handle.readline(MAX_FRONT + 1 - size):
                size += len(line)
                budget.spend("bytes", len(line), path)
                if size > MAX_FRONT:
                    raise UnreadableConfig(f"{path} has too long a start to check")
                if not lines and not line.removeprefix(b"\xef\xbb\xbf").startswith(b"---"):
                    return ""
                # A carriage return ends a line, too: any part may be the closing one.
                parts = line.split(b"\r")
                close = next((i for i, p in enumerate(parts) if p.startswith(b"---")), None)
                if lines and close is not None:
                    lines += parts[:close]
                    break
                lines.append(line)
    except OSError as exc:
        raise UnreadableConfig(f"{path} cannot be read ({exc.strerror})") from exc
    return b"".join(lines).decode("utf-8-sig", errors="replace")


# Front matter is YAML, which botrbac does not parse; it looks for a key that is, or could
# be, `botrbac…`. Each pattern takes what it finds and goes on after it, never back.
_SERVERS_KEY = re.compile(r"mcp_?servers", re.IGNORECASE)
_BETWEEN = re.compile(r"[\s,\[\]{}]+")
_QUOTE = re.compile(r'\\.|"\s*(?P<key>:)?', re.DOTALL)


def names_gateway(front: str) -> bool:
    """Whether a subagent's front matter defines a server that could be called botrbac. One
    that lists a server by its name (`- botrbac`) uses the agent's own, and is fine."""
    # Only at the line ends YAML knows: splitlines() has more.
    lines = front.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if _escaped_key(front, lines):
        return True
    if not _SERVERS_KEY.search(front):
        return False
    for line in lines:
        at = line.find(GATEWAY_NAME)
        if at >= 0 and ":" in line[at:]:
            return True
        if _starts_with_colon(line):  # its key is on a line above
            return True
    # `*name :` and `? name`, keys whose text stands elsewhere. A `*` in a description is
    # not one: a name is given with `&name` first.
    words = _BETWEEN.split(front)
    anchors = {word[1:] for word in words if word.startswith("&")}
    return any(
        word == "?" or (word.startswith("*") and not anchors.isdisjoint((word[1:], word[1:-1])))
        for word in words
    )


def _starts_with_colon(line: str) -> bool:
    start = line.lstrip()[:2]
    return start[:1] == ":" and start != "::"


def _escaped_key(front: str, lines: list[str]) -> bool:
    """A quoted key with an escape in it, which could spell any name."""
    if "\\" not in front:
        return False
    escaped = False
    for found in _QUOTE.finditer(front):
        if found[0].startswith("\\"):
            escaped = True
            continue
        if escaped and found["key"]:
            return True
        escaped = False
    return any(line.lstrip(" \t-{").startswith(("? ", "?\t")) for line in lines)


def _main_checkouts(folders: Iterable[Path]) -> Iterator[Path]:
    """For a git worktree, the repository it belongs to: Claude Code keeps one project
    for both."""
    for folder in _projects(folders):
        try:
            handle = open_file(folder / ".git")
            if handle is None:
                continue
            with handle:
                text = handle.read(5000).decode(errors="replace").strip()
        except (OSError, UnreadableConfig):
            continue  # a folder: the repository itself
        main, sep, _ = text.removeprefix("gitdir:").strip().partition("/.git/worktrees/")
        if sep:
            yield Path(main)


# ---- is it the gateway? ------------------------------------------------------------------


def why_not(spec: Any, mine: bool, folders: list[Path]) -> str:
    """Why this entry is not known to be botrbac's gateway, or "" when it is. The words
    follow "the botrbac server in <file>"."""
    if not isinstance(spec, dict) or not is_gateway(spec):
        return NOT_IT
    form = parse_gateway(spec)
    if form is None or spec.get("type") not in (None, "stdio"):
        return EXTRA
    if any(spec.get(key) for key in _ELSEWHERE_KEYS):
        return EXTRA
    env = spec.get("env") or {}
    if not isinstance(env, dict):
        return EXTRA
    if not mine and (env or set(spec) - _PLAIN_KEYS):
        return EXTRA
    command = str(spec["command"])
    names = {str(n).upper() for n in env}
    if any(n.startswith(_CODE_ENV) and n not in _HARMLESS_ENV for n in names):
        return ENV
    if "PATH" in names and "/" not in command:
        return ENV
    if form.python and not form.isolated:
        return UNSAFE_PYTHON
    if not _is_botrbac(command, form.python, mine, folders):
        return OTHER_PROGRAM
    home = form.home or str(env.get("BOTRBAC_HOME") or "") or state.inherited_home()
    return "" if _same_home(home) else OTHER_HOME


def _same_home(given: str) -> bool:
    path = os.path.expanduser(given)
    return os.path.isabs(path) and os.path.realpath(path) == os.path.realpath(state.home_path())


def _is_botrbac(command: str, python: bool, mine: bool, folders: list[Path]) -> bool:
    on_path = _on_path(folders)
    if not python and "/" not in command:
        # Nothing here would run under that name. The person's own entry is still theirs:
        # their agent may look in more folders than this hook was given.
        return mine if on_path is None else bool(on_path)
    if not os.path.isabs(command):
        return False
    if python:
        # Not where the link leads: every virtual environment links to the same Python.
        if sys.executable and _beside(command) == _beside(sys.executable):
            return True
    elif _is_own_program(command, folders) or (on_path and _beside(command) == _beside(on_path)):
        return True
    return mine and _is_outside(command, folders)


def _beside(path: str) -> tuple[str, str]:
    """(the folder a program is really in, its name; `python3` is `python`)."""
    name = os.path.basename(path)
    return os.path.realpath(os.path.dirname(path)), re.sub(r"^python[0-9.]*\Z", "python", name)


def _is_own_program(path: str, folders: list[Path]) -> bool:
    """This install's `botrbac`, or a link to it. A link the project holds does not count:
    it can lead somewhere else by the next call."""
    started = sys.argv[0] if sys.argv else ""
    own = {
        os.path.realpath(p)
        for p in (
            started if os.path.basename(started) == "botrbac" and os.path.isabs(started) else "",
            os.path.join(os.path.dirname(sys.executable or ""), "botrbac"),
            os.path.join(sysconfig.get_path("scripts") or "", "botrbac"),
        )
        if os.path.isabs(p) and os.path.isfile(p)
    }
    if os.path.realpath(path) not in own:
        return False
    where = os.path.join(*_beside(path))
    return _within(where, os.path.realpath(sys.prefix)) or not _in_project(where, folders)


def _is_outside(path: str, folders: list[Path]) -> bool:
    """A program that is there, and that the project did not bring."""
    real = os.path.realpath(path)
    return os.path.isfile(path) and not any(_in_project(p, folders) for p in (path, real))


def _on_path(folders: list[Path]) -> str | None:
    """The `botrbac` that a bare name runs, "" when it could be one the project brought,
    None when there is none. A relative folder on PATH is one in the project."""
    for entry in os.environ.get("PATH", os.defpath).split(os.pathsep):
        if not os.path.isabs(entry):
            if any(os.path.lexists(folder / entry / "botrbac") for folder in folders):
                return ""
            continue
        path = os.path.join(entry, "botrbac")
        if os.path.isfile(path) and os.access(path, os.X_OK):
            good = _is_own_program(path, folders) or _is_outside(path, folders)
            return path if good else ""
    return None


def why_not_running(runs: Any, found: list[Definition], folders: list[Path]) -> str:
    """`why_not` for what an agent says a server runs, which does not say whose file it is
    from: as strict as for a project's, unless the person's own entry says the same."""
    # The agent leaves out `env` and the rest. A project's entry with the same command and
    # more settings is not missed: definitions() holds it, and check.impostor asks problem().
    if not isinstance(runs, dict):
        return NOT_IT
    same = any(
        one.mine
        and one.name == GATEWAY_NAME
        and isinstance(one.spec, dict)
        and all(one.spec.get(key) == runs.get(key) for key in ("command", "args"))
        for one in found
    )
    return why_not(runs, same, folders)


# ---- telling a person ----------------------------------------------------------------------


def problem(found: Definition, folders: list[Path]) -> str:
    """Why this `botrbac` server is not the gateway, or ""."""
    if found.config.kind == "agent":
        return IN_AGENT_FILE
    return why_not(found.spec, found.mine, folders)


def fix(found: Definition) -> str:
    """What the person does about it, after "Ask the person to"."""
    config, path = found.config, shlex.quote(str(found.config.path))
    if config.kind not in ("agent", "role") and is_gateway(found.spec):
        if config.agent in GATEWAY_FILES:
            own = found.mine and str(config.path) == str(
                Path.home() / GATEWAY_FILES[config.agent][0]
            )
            where = "" if own else f" --file {path}"
            return f"run: botrbac add-gateway --agent {config.agent}{where}"
        if config.agent == "claude-code" and not found.mine:
            return f"run: botrbac wrap claude-code --file {path}"
        if config.agent == "claude-code" and not found.local:
            from .agents import gateway_fix

            return f"run: {gateway_fix('claude-code', update=True)}"
    if config.agent == "claude-code" and config.kind == "json":
        scope = "project" if not found.mine else "local" if found.local else "user"
        return f"run: claude mcp remove --scope {scope} {GATEWAY_NAME}"
    return f"take the {GATEWAY_NAME} server out of {config.path}"


def report(cwd: Path | None = None, only: AgentConfig | None = None) -> list[tuple[str, str]]:
    """(what is wrong, fix) for `botrbac doctor`: what makes the hook stop trusting the
    gateway's own tools in this folder. `only`: in this file."""
    folders = working_folders(cwd) if only is None else folders_here()
    try:
        if only is None:
            found = definitions(folders)
        elif is_own(only.path):
            found = [Definition(only, n, s, True) for n, s in read_servers(only).items()]
        else:
            found = _project_servers(only, Budget())
    except UnreadableConfig as exc:
        return [(f"{exc}: the gateway's tools are not trusted here", "correct that file")]
    out = []
    for one in found:
        if one.name.strip() == GATEWAY_NAME and (why := problem(one, folders)):
            what = f"{one.config.agent}: the {GATEWAY_NAME} server in {one.config.path} {why}"
            out.append((what, fix(one).removeprefix("run: ")))
    return out
