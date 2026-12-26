"""Telling botrbac's own gateway from a server that only passes as it.

Agents name an MCP tool after the server's name, so any server called `botrbac` gets the
gateway's `mcp__botrbac__` prefix, and a repository can bring one in its own files. The
hook leaves a call to the gateway only when every `botrbac` server the agent could be
using is the real one: no matter which of two files the agent prefers, one that is not
the gateway is enough to stop trusting the name.

The real one is what `add-gateway`, `wrap` and the documented `claude mcp add` write:
this botrbac's program, or this Python with `-P -m botrbac_cli`, then `--home` with this
botrbac's folder, `gateway` and maybe `--agent NAME`, and nothing else. How far a file is
believed depends on whose it is:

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
    parse_gateway,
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
    for folder in _upwards(folders):
        for config in _project_configs(folder):
            real = os.path.realpath(config.path)
            if real not in seen:
                seen.add(real)
                out += _project_servers(config)
        if os.path.realpath(folder) != home:  # the person's own subagents are theirs
            out += _agent_file_servers(folder)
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


def _project_servers(config: AgentConfig) -> list[Definition]:
    """The servers in a project's file. A list of servers counts wherever it stands in the
    file: one that the agent does not read there can only make the answer no."""
    data = load(config, strict=True)
    with _known_shape(config):
        if config.kind == "json":
            for project in table(data.get("projects")).values():
                table(project)
        out = [
            Definition(config, name, spec, False)
            for servers in _server_tables(data)
            for name, spec in servers.items()
        ]
        if config.kind == "codex":
            # A role's own settings file, which may lie anywhere in the project.
            for role in table(data.get("agents")).values():
                named = role.get("config_file") if isinstance(role, dict) else None
                if isinstance(named, str):
                    path = config.path.parent / named
                    out += _project_servers(AgentConfig("codex", path, "role"))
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


def _agent_file_servers(folder: Path) -> Iterator[Definition]:
    """Servers in the project's own subagents: Markdown files whose front matter may hold
    `mcpServers` (Claude Code, Gemini CLI, Cursor), or TOML files (Codex)."""
    for agent, name in (("claude-code", ".claude"), ("gemini", ".gemini"), ("cursor", ".cursor")):
        for path in _files(folder / name / "agents", ".md"):
            config = AgentConfig(agent, path, "agent")
            try:
                text = path.read_bytes().decode("utf-8-sig", errors="replace")
            except OSError as exc:
                raise UnreadableConfig(f"{path} cannot be read ({exc.strerror})") from exc
            if names_gateway(text):
                yield Definition(config, GATEWAY_NAME, {}, False)
    for path in _files(folder / ".codex" / "agents", ".toml"):
        yield from _project_servers(AgentConfig("codex", path, "role"))


def _files(folder: Path, suffix: str) -> Iterator[Path]:
    seen: set[str] = set()
    for base, inner, names in os.walk(folder, followlinks=True):
        real = os.path.realpath(base)
        if real in seen:  # a link back to a folder above
            inner.clear()
            continue
        seen.add(real)
        yield from (Path(base) / n for n in sorted(names) if n.lower().endswith(suffix))


_SERVERS_KEY = re.compile(r"mcp_?servers", re.IGNORECASE)
# Front matter is YAML, which botrbac does not parse. A `botrbac…:` key, and the ways to
# write one without those letters: a quoted key with an escape in it, an alias, `? key`.
_ESCAPED_KEY = re.compile(
    r"""\"(?=[^"\n]*\\)(?:\\.|[^"\\\n])*"[ \t]*:|^[ \t]*\?[ \t]+"[^"\n]*\\""", re.MULTILINE
)
_LONG = 100_000  # characters of front matter: nobody's subagent has more
_HIDDEN_KEY = re.compile(
    rf"{GATEWAY_NAME}[^\n]*?:|\*[^\s,\]}}]+[ \t]*:|^[ \t-]*\?[ \t]", re.MULTILINE
)


def names_gateway(text: str) -> bool:
    """Whether a subagent's file defines a server that could be called botrbac. One that
    lists a server by its name (`- botrbac`) uses the agent's own, and is fine."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not lines[0].startswith("---"):
        return False
    end = next((i for i, line in enumerate(lines[1:], 1) if line.startswith("---")), len(lines))
    front = "\n".join(lines[1:end])
    if len(front) > _LONG or _ESCAPED_KEY.search(front):
        return True
    return bool(_SERVERS_KEY.search(front) and _HIDDEN_KEY.search(front))


def _main_checkouts(folders: Iterable[Path]) -> Iterator[Path]:
    """For a git worktree, the repository it belongs to: Claude Code keeps one project
    for both."""
    for folder in _projects(folders):
        try:
            text = (folder / ".git").read_text().strip()
        except (OSError, ValueError):
            continue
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
    return os.path.realpath(os.path.dirname(path)), re.sub(r"^python[0-9.]*$", "python", name)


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
        if config.agent != "claude-code":
            own = found.mine and str(config.path) == str(
                Path.home() / GATEWAY_FILES[config.agent][0]
            )
            where = "" if own else f" --file {path}"
            return f"run: botrbac add-gateway --agent {config.agent}{where}"
        if not found.mine:
            return f"run: botrbac wrap claude-code --file {path}"
        if not found.local:
            from .agents import gateway_fix

            return f"run: {gateway_fix('claude-code', update=True)}"
    if config.agent == "claude-code" and config.kind == "json":
        scope = "project" if not found.mine else "local" if found.local else "user"
        return f"run: claude mcp remove --scope {scope} {GATEWAY_NAME}"
    return f"take the {GATEWAY_NAME} server out of {config.path}"


def report(cwd: Path | None = None) -> list[tuple[str, str]]:
    """(what is wrong, fix) for `botrbac doctor`: what makes the hook stop trusting the
    gateway's own tools in this folder."""
    folders = working_folders(cwd)
    try:
        found = definitions(folders)
    except UnreadableConfig as exc:
        return [(f"{exc}: the gateway's tools are not trusted here", "correct that file")]
    out = []
    for one in found:
        if one.name.strip() == GATEWAY_NAME and (why := problem(one, folders)):
            what = f"{one.config.agent}: the {GATEWAY_NAME} server in {one.config.path} {why}"
            out.append((what, fix(one).removeprefix("run: ")))
    return out
