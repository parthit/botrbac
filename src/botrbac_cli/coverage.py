"""Finding MCP servers that do not go through botrbac, and moving them behind it.

`botrbac doctor` lists servers an agent connects to directly: their calls never reach
Bot RBAC, so the website shows them as unguarded. `botrbac wrap <agent>` moves the
servers in that agent's config behind `botrbac gateway` (the original file is kept as a
backup). This guards against the agent. It cannot stop the person who owns the computer
from editing the files back.
"""

import contextlib
import json
import os
import re
import stat
import tempfile
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from . import state
from .patterns import RESERVED_SERVERS, normalize_server
from .shell import OWN_CODE_ONLY, botrbac_command

GATEWAY_NAME = "botrbac"


@dataclass(frozen=True)
class AgentConfig:
    agent: str
    path: Path
    kind: str  # "json" (an mcpServers object) or "codex" (TOML mcp_servers tables)


def known_configs(cwd: Path | None = None) -> list[AgentConfig]:
    here = cwd or Path.cwd()
    user = Path.home()
    return [
        AgentConfig("claude-code", here / ".mcp.json", "json"),
        AgentConfig("claude-code", user / ".claude.json", "json"),
        AgentConfig("cursor", here / ".cursor" / "mcp.json", "json"),
        AgentConfig("cursor", user / ".cursor" / "mcp.json", "json"),
        AgentConfig("gemini", here / ".gemini" / "settings.json", "json"),
        AgentConfig("gemini", user / ".gemini" / "settings.json", "json"),
        AgentConfig("codex", user / ".codex" / "config.toml", "codex"),
    ]


def installed_command() -> list[str]:
    """botrbac as written into an agent's settings (hooks, the gateway): with this
    folder's absolute path, so a BOTRBAC_HOME the agent sets for a child process cannot
    send the check to a folder holding a policy it wrote itself."""
    return [*botrbac_command(), "--home", str(state.home_path())]


def strip_home(args: list[str]) -> list[str]:
    """`args` without a leading `--home PATH` (or `--home=PATH`)."""
    if args[:1] == ["--home"]:
        return args[2:]
    if args and args[0].startswith("--home="):
        return args[1:]
    return args


def pinned(spec: Any) -> bool:
    """A gateway entry that names botrbac's folder with --home (botrbac from before
    --home existed wrote entries without it)."""
    args = [str(a) for a in (spec or {}).get("args") or []] if isinstance(spec, dict) else []
    options, rest = python_options(args)
    if rest[:2] == ["-m", "botrbac_cli"]:
        args = rest[2:]
    return strip_home(args) != args


def python_options(args: list[str]) -> tuple[tuple[str, ...], list[str]]:
    """(the options botrbac has written after Python's name, the other arguments): `-E -P`,
    `-P` before that, and none before that."""
    for options in (OWN_CODE_ONLY, ("-P",)):
        if tuple(args[: len(options)]) == options:
            return options, args[len(options) :]
    return (), args


def loads_own_code(words: list[str]) -> bool:
    """Whether a command botrbac wrote starts it so that Python's variables cannot change
    the code it loads."""
    options, rest = python_options(words[1:])
    return options == OWN_CODE_ONLY and rest[:2] == ["-m", "botrbac_cli"]


def up_to_date(spec: Any) -> bool:
    """A gateway entry as this botrbac would write it, whichever install it names."""
    return pinned(spec) and loads_own_code([str(spec["command"]), *map(str, spec["args"])])


def stale_gateways(cwd: Path | None = None) -> list[AgentConfig]:
    """Agent files whose botrbac gateway entry is from an older botrbac (no --home, or
    Python's variables change what it loads): run add-gateway (or, for Claude Code, `claude
    mcp add` again) to bring it up to date."""
    out = []
    for config in known_configs(cwd):
        spec = servers_in(config).get(GATEWAY_NAME)
        if is_gateway(spec) and not up_to_date(spec):
            out.append(config)
    return out


def is_gateway(spec: Any) -> bool:
    """An entry written as the gateway's, by this botrbac or an older one. It says nothing
    about what the program is: before trusting one, ask genuine.why_not."""
    if not isinstance(spec, dict) or not isinstance(spec.get("args") or [], list):
        return False
    args = _after_launcher(str(spec.get("command") or ""), [str(a) for a in spec.get("args") or []])
    return args is not None and strip_home(args)[:1] == ["gateway"]


def _after_launcher(command: str, args: list[str]) -> list[str] | None:
    """botrbac's own arguments, or None when neither its program nor Python with its module
    is what runs."""
    name = Path(command).name
    if name == "botrbac":
        return args
    _, args = python_options(args)
    if name.lower().startswith("python") and args[:2] == ["-m", "botrbac_cli"]:
        return args[2:]
    return None


@dataclass(frozen=True)
class GatewayCommand:
    python: bool  # `python -m botrbac_cli`, not the program
    isolated: bool  # with -P: the folder it starts in is not searched for modules
    home: str  # --home, or ""


def parse_gateway(spec: dict[str, Any]) -> GatewayCommand | None:
    """The entry's command line, or None when it is not one botrbac has ever written:
    `[--home PATH] gateway [--agent NAME]` and nothing more."""
    command, args = spec.get("command"), spec.get("args")
    if not isinstance(command, str) or not isinstance(args, list):
        return None
    if not all(isinstance(a, str) for a in args):
        return None
    ours = _after_launcher(command, args)
    if ours is None:
        return None
    rest = strip_home(ours)
    given = ours[: len(ours) - len(rest)]
    tail = rest[1:]
    if len(tail) == 1 and tail[0].startswith("--agent="):
        tail = []
    if len(tail) == 2 and tail[0] == "--agent" and not tail[1].startswith("-"):
        tail = []
    if rest[:1] != ["gateway"] or tail or (given == ["--home"]):
        return None
    home = given[-1].removeprefix("--home=") if given else ""
    if given and not home:
        return None
    return GatewayCommand(Path(command).name != "botrbac", "-P" in python_options(args)[0], home)


class UnreadableConfig(ValueError):
    """An agent's config is there, and botrbac cannot tell which servers it holds."""


def servers_in(config: AgentConfig) -> dict[str, Any]:
    """`read_servers` for telling a person about their files: a file that cannot be read
    has none. Never for a decision, where "none" would allow the call."""
    try:
        return read_servers(config)
    except UnreadableConfig:
        return {}


def read_servers(config: AgentConfig) -> dict[str, Any]:
    """name -> spec, for every server block in the file (Claude's per-project ones too).
    None when there is no file. Raises UnreadableConfig when there is one and it cannot be
    read: the agent may still have found a server in it."""
    data = load(config)
    try:
        found = dict(table(data.get("mcp_servers" if config.kind == "codex" else "mcpServers")))
        for project in table(data.get("projects")).values():
            found.update(table(table(project).get("mcpServers")))
    except TypeError as exc:
        raise UnreadableConfig(f"{config.path} has a shape botrbac does not know") from exc
    return {str(k): v for k, v in found.items() if isinstance(v, dict)}


def open_file(path: Path) -> BinaryIO | None:
    """An ordinary file to read, None when there is none. Raises UnreadableConfig for
    anything else: a pipe or a device could keep the reader waiting for ever."""
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise UnreadableConfig(f"{path} cannot be read (it is not an ordinary file)")
        # Should a pipe take its place just now, opening it does not wait either.
        handle = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise UnreadableConfig(f"{path} cannot be read ({exc.strerror})") from exc
    return os.fdopen(handle, "rb")


def load(config: AgentConfig, limit: int | None = None) -> dict[str, Any]:
    """The file as a table, {} when there is none or it is empty. Raises UnreadableConfig.
    `limit` is for a project's file: one with more bytes is refused, and so is a key that
    stands twice in one JSON object, as programs differ on which of the two they take."""
    handle = open_file(config.path)
    if handle is None:
        return {}
    try:
        with handle:
            raw = handle.read() if limit is None else handle.read(limit + 1)
    except OSError as exc:
        raise UnreadableConfig(f"{config.path} cannot be read ({exc.strerror})") from exc
    if limit is not None and len(raw) > limit:
        raise UnreadableConfig(f"{config.path} is too large to check")
    # As Node reads a file: a byte that is not UTF-8 does not hide the rest of it.
    text = raw.decode("utf-8-sig", errors="replace")
    if not text.strip():
        return {}
    json_file = config.kind == "json"
    # Reading `a.b.c = 1` takes tomllib the square of its parts.
    deep = not json_file and any(line.count(".") > MAX_TOML_DOTS for line in text.split("\n"))
    if limit is not None and deep:
        raise UnreadableConfig(f"{config.path} is too complicated to check")
    try:
        data = (
            _read_json(text, _once if limit is not None else None)
            if json_file
            else tomllib.loads(text)
        )
        return table(data)
    except _Twice as exc:
        raise UnreadableConfig(f"{config.path} has the same key twice") from exc
    except (ValueError, RecursionError) as exc:
        kind = "JSON" if json_file else "TOML"
        raise UnreadableConfig(f"{config.path} is not valid {kind}") from exc
    except TypeError as exc:
        raise UnreadableConfig(f"{config.path} has a shape botrbac does not know") from exc


MAX_TOML_DOTS = 100  # in one line


class _Twice(Exception):
    pass


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise _Twice
    return out


# A string or a comment that never ends, kept whole, or a comment: Gemini CLI allows
# comments in its settings. Each match goes on to the end of what it began, so that no part
# of the text is looked at more than twice.
_COMMENT = re.compile(
    r"""(?P<keep>"(?:[^"\\]+|\\.)*"?|/\*(?!.*?\*/).*)|//[^\r\n]*|/\*.*?\*/""", re.DOTALL
)


def _read_json(text: str, pairs: Callable[[list[tuple[str, Any]]], Any] | None = None) -> Any:
    try:
        return json.loads(text, object_pairs_hook=pairs)
    except ValueError:
        text = _COMMENT.sub(lambda m: m["keep"] or " ", text)
        return json.loads(text, object_pairs_hook=pairs)


def table(value: Any) -> dict[str, Any]:
    """`value` as a table, {} when it is not set. TypeError when it is something else."""
    if value is not None and not isinstance(value, dict):
        raise TypeError
    return value or {}


def unguarded(cwd: Path | None = None) -> list[tuple[AgentConfig, str]]:
    """Servers that do not go through botrbac's gateway, one that passes as it included."""
    from . import genuine

    folders = genuine.folders_here(cwd)
    out = []
    for config in known_configs(cwd):
        for name, spec in servers_in(config).items():
            if genuine.why_not(spec, genuine.is_own(config.path), folders):
                out.append((config, name))
    return out


def to_upstream(spec: dict[str, Any]) -> dict[str, Any] | None:
    """An agent's server entry as a gateway upstream, or None if the gateway can't run it."""
    for name, kind in (("args", list), ("headers", dict), ("env", dict)):
        if spec.get(name) and not isinstance(spec[name], kind):
            return None  # not a shape botrbac knows: it stays where it is
    url = spec.get("url") or spec.get("httpUrl")
    if url:
        if "sse" in str(spec.get("type") or ""):
            return None  # the old SSE transport: leave it where it is
        return {"url": str(url), "headers": dict(spec.get("headers") or {})}
    if spec.get("command"):
        out: dict[str, Any] = {
            "command": str(spec["command"]),
            "args": [str(a) for a in spec.get("args") or []],
        }
        if spec.get("env"):
            out["env"] = {str(k): str(v) for k, v in dict(spec["env"]).items()}
        if spec.get("cwd"):
            out["cwd"] = str(spec["cwd"])
        return out
    return None


def gateway_entry(agent: str) -> dict[str, Any]:
    command = installed_command()
    return {"command": command[0], "args": [*command[1:], "gateway", "--agent", agent]}


Found = list[tuple[str, dict[str, Any]]]  # a server's name in the agent's file, its upstream


def _keep_servers(found: Found, dry_run: bool) -> list[tuple[str, str]]:
    """Put these servers behind the gateway, next to the ones it has. Returns each one's
    old name and its name there. The names are chosen where the file is changed: two `wrap`
    runs at once must not both take a free one.

    Raises state.Damaged when config.json cannot be read: what is written next must not
    leave its servers out."""
    state.require_intact("config.json")
    moved: list[tuple[str, str]] = []

    def change(data: dict[str, Any]) -> None:
        servers = dict(data.get("servers") or {})
        moved.extend((name, _place(name, upstream, servers)) for name, upstream in found)
        if found:
            data["servers"] = servers

    if dry_run:
        change(dict(state.read_json("config.json") or {}))
    else:
        state.update_json("config.json", change)
        if len(moved) != len(found):  # damaged at this very moment: nothing was kept
            state.require_intact("config.json")
            raise ValueError("botrbac's config.json changed; nothing was moved. Run this again")
    return moved


def add_server(name: str, spec: dict[str, Any]) -> dict[str, Any]:
    """Put one server behind the gateway under exactly this name. Returns the server that
    has the name afterwards: `spec`, or the one that was there first."""
    state.require_intact("config.json")
    holder: dict[str, Any] = {}

    def change(data: dict[str, Any]) -> None:
        servers = dict(data.get("servers") or {})
        holder.update(servers.setdefault(name, spec))
        data["servers"] = servers

    state.update_json("config.json", change)
    state.require_intact("config.json")
    return holder


_TABLES = ("mcpServers", "projects")


def wrap(config: AgentConfig, dry_run: bool = False) -> dict[str, Any]:
    """Move the file's servers behind the gateway. Returns what was done; nothing is
    written when there was nothing to do.

    In Claude Code's ~/.claude.json, servers set for one project (under `projects`) are
    moved too; the gateway entry itself goes at the top level, which covers them all."""
    if config.kind == "codex":
        return _wrap_codex(config, dry_run)
    data = read_settings(config.path)
    before = json.dumps(data)
    if any(data.get(k) is not None and not isinstance(data[k], dict) for k in _TABLES):
        raise ValueError(f"{config.path} has a shape botrbac does not know; it was left as it is")
    gateway = _gateway_step(table(data.get("mcpServers")).get(GATEWAY_NAME), config.agent)
    found: Found = []
    kept: list[str] = []
    assumed_http: list[str] = []
    replaced = False
    blocks = [data]
    for project in (data.get("projects") or {}).values():
        if isinstance(project, dict) and isinstance(project.get("mcpServers"), dict):
            blocks.append(project)
    for block in blocks:
        servers = dict(block.get("mcpServers") or {})
        remaining: dict[str, Any] = {}
        for name, spec in servers.items():
            if is_gateway(spec) and (name == GATEWAY_NAME or _trusted(config, spec)):
                if block is data:
                    remaining[name] = spec
                continue
            upstream = to_upstream(spec) if isinstance(spec, dict) else None
            if upstream is None and name == GATEWAY_NAME:
                replaced = True  # the gateway's own entry takes its place
                continue
            if upstream is None:
                kept.append(name)
                remaining[name] = spec
                continue
            if "url" in upstream and not spec.get("type") and not spec.get("httpUrl"):
                assumed_http.append(name)
            found.append((name, upstream))
        if block is data:
            remaining[GATEWAY_NAME] = gateway_entry(config.agent)
        block["mcpServers"] = remaining
    changed = json.loads(before) != data
    text = json_text(data)
    # The gateway's list first: if the second write fails, no server is lost, and running
    # this again finds the same entries there.
    moved = _keep_servers(found, dry_run or not changed)
    result = {
        "file": str(config.path),
        "moved": moved,
        "kept": kept,
        "assumed_http": assumed_http,
        "gateway": gateway,
        "backup": None,
        "replaced": replaced,
    }
    if changed and not dry_run:
        result["backup"] = backup_file(config.path)
        write_atomic(config.path, text)
    return result


def _trusted(config: AgentConfig, spec: Any) -> bool:
    from . import genuine

    return not genuine.why_not(spec, genuine.is_own(config.path), genuine.folders_here())


def _gateway_step(entry: Any, agent: str) -> str:
    """What putting the gateway into a file that has `entry` under its name does to it:
    "add", "update" (one from an older botrbac), or ""."""
    if not is_gateway(entry):
        return "add"
    return "" if entry == gateway_entry(agent) else "update"


def _wrap_codex(config: AgentConfig, dry_run: bool) -> dict[str, Any]:
    """Codex keeps servers in TOML. Copy them behind the gateway and add the gateway's
    own table; the old tables are listed for the person to delete (we do not rewrite
    their TOML)."""
    before = _read_toml(config.path)
    servers = servers_in(config)
    found: Found = []
    kept = []
    for name, spec in servers.items():
        if is_gateway(spec) and (name == GATEWAY_NAME or _trusted(config, spec)):
            continue
        upstream = to_upstream(spec)
        if upstream is None:
            kept.append(name)
            continue
        found.append((name, upstream))
    moved = _keep_servers(found, dry_run)
    result: dict[str, Any] = {
        "file": str(config.path),
        "moved": moved,
        "kept": kept,
        "assumed_http": [],
        "gateway": "" if GATEWAY_NAME in servers else "add",
        "backup": None,
        "delete_tables": [f"[mcp_servers.{name}]" for name, _ in moved],
    }
    if GATEWAY_NAME in servers and not is_gateway(servers[GATEWAY_NAME]):
        # A table of the person's own already uses the gateway's name: say so rather
        # than silently leave Codex without the gateway.
        result["name_taken"] = True
    if GATEWAY_NAME not in servers and not dry_run:
        entry = gateway_entry("codex")
        args = ", ".join(json.dumps(a) for a in entry["args"])
        block = (
            f"\n[mcp_servers.{GATEWAY_NAME}]\ncommand = {json.dumps(entry['command'])}\n"
            f"args = [{args}]\n"
        )
        result["backup"] = backup_file(config.path)
        write_atomic(config.path, before + block)
    return result


def _read_toml(path: Path) -> str:
    """Codex's config as text, "" when there is none. Raises ValueError when it is not
    TOML: adding to it would not work, and could hide what is wrong with it."""
    if not path.exists():
        return ""
    try:
        text = path.read_text(encoding="utf-8")
        tomllib.loads(text)
    except ValueError as exc:
        raise ValueError(f"{path} is not valid TOML; it was left as it is") from exc
    return text


# `botrbac add-gateway --agent X`: the user-wide config file it edits.
GATEWAY_FILES = {
    "cursor": (Path(".cursor") / "mcp.json", "json"),
    "gemini": (Path(".gemini") / "settings.json", "json"),
    "codex": (Path(".codex") / "config.toml", "codex"),
}


def add_gateway(config: AgentConfig, dry_run: bool = False) -> dict[str, Any]:
    """Add the `botrbac` gateway entry to one agent config and change nothing else.

    Running it again changes nothing. An entry called `botrbac` that is not the gateway is
    left alone and reported (`name_taken`). The file is backed up before it changes."""
    result: dict[str, Any] = {"file": str(config.path), "changed": False, "backup": None}
    existing = servers_in(config) if config.path.exists() else {}
    update = False
    if GATEWAY_NAME in existing:
        if not is_gateway(existing[GATEWAY_NAME]):
            result["name_taken"] = True
            return result
        if up_to_date(existing[GATEWAY_NAME]) and _trusted(config, existing[GATEWAY_NAME]):
            return result
        update = True  # from an older botrbac, or not one the hook trusts: write it again
    entry = gateway_entry(config.agent)
    if config.kind == "codex":
        before = _read_toml(config.path)
        args = ", ".join(json.dumps(a) for a in entry["args"])
        table = (
            f"[mcp_servers.{GATEWAY_NAME}]\n"
            f"command = {json.dumps(entry['command'])}\nargs = [{args}]\n"
        )
        if update:
            # Replace the old table, up to the next table header or the end.
            pattern = re.compile(
                rf"^\[mcp_servers\.{GATEWAY_NAME}\]\s*\n(?:(?!\[).*\n?)*", re.MULTILINE
            )
            text, n = pattern.subn(lambda _m: table, before, count=1)
            written = (tomllib.loads(text).get("mcp_servers") or {}).get(GATEWAY_NAME)
            if n != 1 or not _trusted(config, written):
                raise ValueError(
                    f"{config.path}: could not update the botrbac entry; it was left as it is"
                )
        else:
            sep = "" if not before or before.endswith("\n") else "\n"
            text = f"{before}{sep}\n{table}"
    else:
        data = read_settings(config.path)
        if not isinstance(data.get("mcpServers", {}), dict):
            raise ValueError(
                f"{config.path} has a shape botrbac does not know; it was left as it is"
            )
        data.setdefault("mcpServers", {})[GATEWAY_NAME] = entry
        text = json_text(data)
    result["changed"] = True
    if dry_run:
        return result
    result["backup"] = backup_file(config.path)
    write_atomic(config.path, text)
    return result


def backup_file(path: Path) -> str | None:
    """A copy of the file before it changes, readable by this user only (it can hold
    the servers' keys). Never written over an earlier copy: two commands in one second
    would lose the person's own file, the one before botrbac changed anything."""
    if not path.exists():
        return None
    content = path.read_bytes()
    name = f"{path.name}.botrbac-backup-{int(time.time())}"
    backup, n = path.with_name(name), 1
    while True:
        try:
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            n += 1
            backup = path.with_name(f"{name}-{n}")
            continue
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        return str(backup)


def read_settings(path: Path) -> dict[str, Any]:
    """An agent's JSON settings, {} when there is no file. Raises ValueError, naming the
    file, when it is not a JSON object."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig") or "{}")
    except ValueError as exc:
        raise ValueError(f"{path} is not valid JSON; it was left as it is") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object; it was left as it is")
    return data


def json_text(data: dict[str, Any]) -> str:
    """Settings as botrbac writes them back. Letters stay letters: é, not \\u00e9. Half of
    an emoji, which JavaScript leaves when it cuts a text short, cannot be written as
    UTF-8: then every letter is escaped, which reads back the same."""
    text = json.dumps(data, indent=2, ensure_ascii=False)
    try:
        text.encode()
    except UnicodeEncodeError:
        text = json.dumps(data, indent=2)
    return text + "\n"


def write_atomic(path: Path, text: str) -> None:
    """Replace the file in one step, keeping its permissions, so an agent that reads or
    writes it at the same moment never sees half a file. A symlink (a dotfile manager's)
    stays a symlink: the file it points to is the one replaced."""
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def _place(name: str, upstream: dict[str, Any], upstreams: dict[str, Any]) -> str:
    """Add `upstream` under a free name, or reuse the name of an identical one (the same
    server configured in two agents)."""
    for existing, spec in upstreams.items():
        if spec == upstream:
            return existing
    target = _free_name(normalize_server(name), upstreams)
    upstreams[target] = upstream
    return target


def _free_name(name: str, taken: dict[str, Any]) -> str:
    if name in (GATEWAY_NAME, *RESERVED_SERVERS):
        name = f"{name}-upstream"
    candidate, n = name, 2
    while candidate in taken:
        candidate = f"{name}-{n}"
        n += 1
    return candidate
