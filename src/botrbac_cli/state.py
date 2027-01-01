"""Files the CLI keeps on this computer, all under one directory.

`botrbac --home PATH`, else `$BOTRBAC_HOME`, else `~/.config/botrbac`. The commands
botrbac writes into agents' settings (hooks, the gateway) name the folder with --home,
so a BOTRBAC_HOME an agent sets for a child process cannot point them at another one.

- credentials.json  server URL and this terminal's tokens (mode 0600)
- policy.json       the last policy the server sent, with when it was fetched
- config.json       the MCP servers `botrbac gateway` sits in front of
- audit.db          audit rows waiting to be sent (SQLite)
- sessions/         one file per `botrbac run` session
- state.json        tools seen and unguarded servers, reported at the next sync
"""

import contextlib
import json
import os
import tempfile
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .jsontext import json_object

_HOME_OVERRIDE: Path | None = None
_INHERITED: str | None = None  # BOTRBAC_HOME as this process was given it, before --home


def set_home(path: str | os.PathLike[str] | None) -> None:
    """Use this folder whatever BOTRBAC_HOME says (`botrbac --home PATH`)."""
    global _HOME_OVERRIDE, _INHERITED
    if _HOME_OVERRIDE is None:
        _INHERITED = os.environ.get("BOTRBAC_HOME")
    _HOME_OVERRIDE = Path(path).expanduser().absolute() if path else None


def home() -> Path:
    path = _HOME_OVERRIDE or Path(
        os.environ.get("BOTRBAC_HOME") or Path.home() / ".config" / "botrbac"
    )
    if path.is_dir():
        # It holds tokens and the audit record: this user only, even if it was made
        # with a looser umask.
        with contextlib.suppress(OSError):
            if path.stat().st_mode & 0o077:
                os.chmod(path, 0o700)
    else:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def inherited_home() -> str:
    """The folder a botrbac started without --home uses here: the agent gives it the same
    BOTRBAC_HOME it gave this process."""
    given = os.environ.get("BOTRBAC_HOME") if _HOME_OVERRIDE is None else _INHERITED
    return given or str(Path.home() / ".config" / "botrbac")


def home_path() -> Path:
    """The folder as an absolute path, for commands written into agents' settings."""
    return home().absolute()


@contextlib.contextmanager
def file_lock(name: str) -> Iterator[None]:
    """An exclusive lock across processes on `name` in the folder (POSIX flock); where
    fcntl is missing (Windows), no lock."""
    with open(home() / name, "a", encoding="utf-8") as handle:
        try:
            import fcntl
        except ImportError:  # Windows
            yield
            return
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def read_json(name: str, default: Any = None) -> Any:
    try:
        return json.loads((home() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# What to do about each file botrbac cannot work without, when it is damaged.
FIXES = {
    "credentials.json": "Run botrbac login to sign in again; it writes a new one.",
    "policy.json": "Run botrbac sync to fetch this computer's role again; it writes a new one.",
    "state.json": "Rename it (for example to state.json.damaged), then run botrbac sync; "
    "botrbac starts a new one.",
    "config.json": "It lists your MCP servers: correct it in an editor, or rename it and add "
    "them again with botrbac servers add.",
}


class Damaged(Exception):
    """One of botrbac's own files is there but cannot be used. The message names the
    file and what to do; the hook blocks every call while it lasts."""

    def __init__(self, name: str, why: str):
        self.name = name
        self.why = why
        fix = FIXES.get(name, "Move it aside and run the command again.")
        super().__init__(f"botrbac's {name} ({home() / name}) is damaged: {why}. {fix}")


def _is_number(value: Any) -> bool:
    if value is None:
        return True
    try:
        float(value)
    except (TypeError, ValueError):
        return False
    return not isinstance(value, bool)


def _shape(name: str, data: dict[str, Any]) -> str:
    """Why a parsed file's fields cannot be used, or "" (only the fields botrbac reads)."""
    if name == "credentials.json":
        for key in ("server", "access_token", "refresh_token", "terminal_id", "policy_key"):
            if data.get(key) is not None and not isinstance(data[key], str):
                return f"its {key} is not text"
        if not _is_number(data.get("expires_at")):
            return "its expires_at is not a number"
    elif name == "policy.json":
        pol = data.get("policy")
        if not isinstance(pol, dict):
            return "it holds no role"
        if not _is_number(data.get("fetched_at")):
            return "its fetched_at is not a number"
        if "role" in pol and not isinstance(pol["role"], dict):
            return "its role is not an object"
        if pol.get("terminal") is not None and not isinstance(pol["terminal"], dict):
            return "its terminal is not an object"
        for key in ("roles", "revoked_sessions"):
            if pol.get(key) is not None and not isinstance(pol[key], list):
                return f"its {key} is not a list"
        role = pol.get("role") or {}
        if role.get("patterns") is not None and not isinstance(role["patterns"], list):
            return "its role's patterns are not a list"
        if not all(isinstance(pattern, str) for pattern in role.get("patterns") or []):
            return "its role's patterns are not all text"
        if not _is_number(role.get("offline_days")) or not _is_number(pol.get("issued_at")):
            return "its role's dates are not numbers"
    elif name == "state.json":
        if data.get("checkpoint") is not None and not isinstance(data["checkpoint"], dict):
            return "its checkpoint is not an object"
        for key in ("tools", "unguarded", "hooks_expected"):
            if data.get(key) is not None and not isinstance(data[key], list):
                return f"its {key} is not a list"
    elif name == "config.json":
        servers = data.get("servers")
        if servers is not None and not isinstance(servers, dict):
            return "its servers is not an object"
        return next(filter(None, map(server_problem, servers or {}, (servers or {}).values())), "")
    return ""


def server_problem(server: str, spec: Any) -> str:
    """Why one server in config.json cannot be used, or ""."""
    if not isinstance(spec, dict):
        return f"its server {server!r} is not an object"
    if spec.get("args") is not None and not isinstance(spec["args"], list):
        return f"the args of its server {server!r} are not a list"
    if "sender_fields" in spec:
        from .senders import problem as sender_problem

        # Left out, agents could type any name again: the server is not used at all.
        if why := sender_problem(spec["sender_fields"]):
            return f"the sender_fields of its server {server!r} are {why}"
    return ""


def problem(name: str) -> str:
    """Why the file `name` cannot be used, or "" when it is fine or not there at all."""
    try:
        text = (home() / name).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except OSError as exc:
        return f"it cannot be read ({exc.strerror or type(exc).__name__})"
    except UnicodeDecodeError:
        return "it is not text"
    try:
        data = json.loads(text)
    except ValueError:
        return "it is not valid JSON"
    if not isinstance(data, dict):
        return "it is not a JSON object"
    return _shape(name, data)


def require_intact(*names: str) -> None:
    """Raise Damaged for the first of `names` that is there but cannot be used."""
    for name in names:
        why = problem(name)
        if why:
            raise Damaged(name, why)


def write_json(name: str, data: Any) -> Path:
    """Write the file in one step, readable by this user only (mkstemp makes it so)."""
    target = home() / name
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
        os.replace(tmp, target)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
    return target


_updating = threading.local()


def update_json(name: str, change: Callable[[dict[str, Any]], None]) -> None:
    """Read the file, let `change` edit what it holds, and write it back if it differs.

    One process (or thread) at a time, so two never lose each other's change. `change`
    must only edit: the others wait for it, so nothing slow such as a request. A damaged
    file is left as it is: writing over it would hide the damage."""
    open_files: dict[str, dict[str, Any]] = _updating.__dict__
    if name in open_files:  # from inside another update's `change`: part of that one
        change(open_files[name])
        return
    with file_lock(f".{name.replace('/', '-')}.lock"):  # beside the others, for a file in a folder
        if problem(name):
            return
        data = read_json(name, {})
        before = json.dumps(data, sort_keys=True)
        open_files[name] = data
        try:
            change(data)
        finally:
            del open_files[name]
        if json.dumps(data, sort_keys=True) != before:
            write_json(name, data)


def remove(name: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        (home() / name).unlink()


def note_seen(tools: list[str] | None = None, unguarded: list[str] | None = None) -> None:
    """Remember what to report at the next sync (tools for the website's role picker)."""

    def change(data: dict[str, Any]) -> None:
        if tools:
            known = set(data.get("tools") or [])
            data["tools"] = sorted(known | set(tools))[:500]
        if unguarded is not None:
            data["unguarded"] = sorted(set(unguarded))[:50]

    update_json("state.json", change)


ROUTES_FILE = "routes.json"
MAX_ROUTES = 5000


def _alive(pid: int) -> bool:
    if os.name == "nt":
        return True  # os.kill would end the process there; keep every list instead
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # it exists, under another user
    return True


def _route_owners() -> dict[str, list[str]] | None:
    """gateway pid -> the tool names it offers, or None when the file is not there. A
    file that is there but cannot be read counts as offering nothing."""
    try:
        text = (home() / ROUTES_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return {}
    try:
        owners = json_object(text).get("gateways")
    except ValueError:
        return {}
    if not isinstance(owners, dict):
        return {}
    return {
        str(pid): [str(n) for n in names]
        for pid, names in owners.items()
        if isinstance(names, list) and str(pid).isdigit()
    }


def note_routes(exposed: list[str]) -> None:
    """Remember the tool names this gateway offers (`<server>__<tool>`). The hook reads
    them to tell the gateway's own tools from another server's that only look like them.
    Each running gateway keeps its own list; one that has exited is dropped, so a tool
    no gateway offers any more stops counting."""
    with file_lock("routes.lock"):
        owners = {pid: names for pid, names in (_route_owners() or {}).items() if _alive(int(pid))}
        owners[str(os.getpid())] = sorted(set(exposed))[:MAX_ROUTES]
        write_json(ROUTES_FILE, {"gateways": owners})


def routes() -> set[str] | None:
    """What the running gateways offer, or None when no gateway has ever written the list
    (one started before botrbac kept it). A damaged file offers nothing: the hook then
    treats every `mcp__botrbac__` call as going around the gateway."""
    owners = _route_owners()
    if owners is None:
        return None
    return {name for pid, names in owners.items() if _alive(int(pid)) for name in names}
