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
import shutil
import stat
import tempfile
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import state
from .patterns import RESERVED_SERVERS, normalize_server
from .shell import botrbac_command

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
    if args[:1] == ["-P"]:
        args = args[1:]
    if args[:2] == ["-m", "botrbac_cli"]:
        # Without botrbac on PATH the entry runs `python -m botrbac_cli --home PATH …`.
        args = args[2:]
    return strip_home(args) != args


def stale_gateways(cwd: Path | None = None) -> list[AgentConfig]:
    """Agent files whose botrbac gateway entry has no --home: run add-gateway (or, for
    Claude Code, `claude mcp add` again) to bring it up to date."""
    out = []
    for config in known_configs(cwd):
        spec = servers_in(config).get(GATEWAY_NAME)
        if is_gateway(spec) and not pinned(spec):
            out.append(config)
    return out


def is_gateway(spec: Any) -> bool:
    if not isinstance(spec, dict):
        return False
    command = str(spec.get("command") or "")
    args = [str(a) for a in spec.get("args") or []]
    if Path(command).name == "botrbac" and strip_home(args)[:1] == ["gateway"]:
        return True
    return "botrbac_cli" in args and "gateway" in args


def servers_in(config: AgentConfig) -> dict[str, Any]:
    """name -> spec, for every server block in the file (Claude's per-project ones too)."""
    try:
        text = config.path.read_text()
    except OSError:
        return {}
    try:
        data = tomllib.loads(text) if config.kind == "codex" else json.loads(text)
    except (ValueError, tomllib.TOMLDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    key = "mcp_servers" if config.kind == "codex" else "mcpServers"
    found = dict(data.get(key) or {})
    for project in (data.get("projects") or {}).values():
        if isinstance(project, dict):
            found.update(project.get("mcpServers") or {})
    return {str(k): v for k, v in found.items() if isinstance(v, dict)}


def unguarded(cwd: Path | None = None) -> list[tuple[AgentConfig, str]]:
    out = []
    for config in known_configs(cwd):
        for name, spec in servers_in(config).items():
            if not is_gateway(spec):
                out.append((config, name))
    return out


def to_upstream(spec: dict[str, Any]) -> dict[str, Any] | None:
    """An agent's server entry as a gateway upstream, or None if the gateway can't run it."""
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


def wrap(config: AgentConfig, dry_run: bool = False) -> dict[str, Any]:
    """Move the file's servers behind the gateway. Returns what was done.

    In Claude Code's ~/.claude.json, servers set for one project (under `projects`) are
    moved too; the gateway entry itself goes at the top level, which covers them all."""
    if config.kind == "codex":
        return _wrap_codex(config, dry_run)
    try:
        data = json.loads(config.path.read_text()) if config.path.exists() else {}
    except ValueError as exc:
        raise ValueError(f"{config.path} is not valid JSON") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{config.path} is not a JSON object")
    upstreams = dict((state.read_json("config.json", {}) or {}).get("servers") or {})
    moved: list[tuple[str, str]] = []
    kept: list[str] = []
    assumed_http: list[str] = []
    blocks = [data]
    for project in (data.get("projects") or {}).values():
        if isinstance(project, dict) and isinstance(project.get("mcpServers"), dict):
            blocks.append(project)
    for block in blocks:
        servers = dict(block.get("mcpServers") or {})
        remaining: dict[str, Any] = {}
        for name, spec in servers.items():
            if is_gateway(spec):
                if block is data:
                    remaining[name] = spec
                continue
            upstream = to_upstream(spec) if isinstance(spec, dict) else None
            if upstream is None:
                kept.append(name)
                remaining[name] = spec
                continue
            if "url" in upstream and not spec.get("type") and not spec.get("httpUrl"):
                assumed_http.append(name)
            moved.append((name, _place(name, upstream, upstreams)))
        if block is data:
            remaining[GATEWAY_NAME] = gateway_entry(config.agent)
        block["mcpServers"] = remaining
    result = {
        "file": str(config.path),
        "moved": moved,
        "kept": kept,
        "assumed_http": assumed_http,
        "backup": None,
    }
    if dry_run:
        return result
    result["backup"] = backup_file(config.path)
    write_atomic(config.path, json.dumps(data, indent=2) + "\n")
    cfg = state.read_json("config.json", {}) or {}
    cfg["servers"] = upstreams
    state.write_json("config.json", cfg, private=True)
    return result


def _wrap_codex(config: AgentConfig, dry_run: bool) -> dict[str, Any]:
    """Codex keeps servers in TOML. Copy them behind the gateway and add the gateway's
    own table; the old tables are listed for the person to delete (we do not rewrite
    their TOML)."""
    servers = servers_in(config)
    upstreams = dict((state.read_json("config.json", {}) or {}).get("servers") or {})
    moved, kept = [], []
    for name, spec in servers.items():
        if is_gateway(spec):
            continue
        upstream = to_upstream(spec)
        if upstream is None:
            kept.append(name)
            continue
        moved.append((name, _place(name, upstream, upstreams)))
    result: dict[str, Any] = {
        "file": str(config.path),
        "moved": moved,
        "kept": kept,
        "assumed_http": [],
        "backup": None,
        "delete_tables": [f"[mcp_servers.{name}]" for name, _ in moved],
    }
    if GATEWAY_NAME in servers and not is_gateway(servers[GATEWAY_NAME]):
        # A table of the person's own already uses the gateway's name: say so rather
        # than silently leave Codex without the gateway.
        result["name_taken"] = True
    if dry_run:
        return result
    if GATEWAY_NAME not in servers:
        entry = gateway_entry("codex")
        args = ", ".join(json.dumps(a) for a in entry["args"])
        block = (
            f"\n[mcp_servers.{GATEWAY_NAME}]\ncommand = {json.dumps(entry['command'])}\n"
            f"args = [{args}]\n"
        )
        before = config.path.read_text() if config.path.exists() else ""
        result["backup"] = backup_file(config.path)
        write_atomic(config.path, before + block)
    cfg = state.read_json("config.json", {}) or {}
    cfg["servers"] = upstreams
    state.write_json("config.json", cfg, private=True)
    return result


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
        if pinned(existing[GATEWAY_NAME]):
            return result
        update = True  # from an older botrbac: rewrite it with --home
    entry = gateway_entry(config.agent)
    if config.kind == "codex":
        before = config.path.read_text() if config.path.exists() else ""
        if before.strip():
            try:
                tomllib.loads(before)
            except tomllib.TOMLDecodeError as exc:
                raise ValueError(f"{config.path} is not valid TOML; it was left as it is") from exc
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
            if n != 1 or not is_gateway(
                (tomllib.loads(text).get("mcp_servers") or {}).get(GATEWAY_NAME)
            ):
                raise ValueError(
                    f"{config.path}: could not update the botrbac entry; it was left as it is"
                )
        else:
            sep = "" if not before or before.endswith("\n") else "\n"
            text = f"{before}{sep}\n{table}"
    else:
        try:
            data = json.loads(config.path.read_text() or "{}") if config.path.exists() else {}
        except ValueError as exc:
            raise ValueError(f"{config.path} is not valid JSON; it was left as it is") from exc
        if not isinstance(data, dict) or not isinstance(data.get("mcpServers", {}), dict):
            raise ValueError(
                f"{config.path} has a shape botrbac does not know; it was left as it is"
            )
        data.setdefault("mcpServers", {})[GATEWAY_NAME] = entry
        text = json.dumps(data, indent=2) + "\n"
    result["changed"] = True
    if dry_run:
        return result
    result["backup"] = backup_file(config.path)
    write_atomic(config.path, text)
    return result


def backup_file(path: Path) -> str | None:
    """A copy of the file before it changes, readable by this user only (it can hold
    the servers' keys)."""
    if not path.exists():
        return None
    backup = path.with_name(f"{path.name}.botrbac-backup-{int(time.time())}")
    shutil.copy2(path, backup)
    os.chmod(backup, 0o600)
    return str(backup)


def write_atomic(path: Path, text: str) -> None:
    """Replace the file in one step, keeping its permissions, so an agent that reads or
    writes it at the same moment never sees half a file. A symlink (a dotfile manager's)
    stays a symlink: the file it points to is the one replaced."""
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as handle:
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
