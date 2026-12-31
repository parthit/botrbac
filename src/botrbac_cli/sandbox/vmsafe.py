"""Safe defaults for `botrbac vm run` (prototype): what the sandbox never gets from the host.

- **No host sockets.** The sandbox never gets the SSH agent (`SSH_AUTH_SOCK`), the Docker or
  Podman socket, or any other socket on the host: a socket reaches a program outside the
  sandbox (`docker run -v /:/host`, `ssh-add -L` and signing as you), which the file rules
  cannot see. `check_docker_args` refuses a `docker run` line that would share one, use the
  host's network (where abstract Unix sockets live), PID, IPC or user namespace, or run
  privileged. Every line `vm run` builds goes through it.
- **No host environment** but what `-e` names: Docker passes nothing else in. Naming
  `SSH_AUTH_SOCK` is refused; naming another variable that points at a host socket
  (`DOCKER_HOST`, `DBUS_SESSION_BUS_ADDRESS`, ...) gets a warning, since the socket itself is
  not shared and the variable only says where it is on the host.
- **Only the project folder.** A shared folder that is or holds your home folder or
  botrbac's, or holds the rules or audit folder, is refused (`--unsafe-folder` shares the first
  two anyway and says so; the rules and audit folders never: an agent that can write its own
  rules or audit rows defeats both). Folders are compared by resolved path and by device and
  inode, so another spelling on a disk that ignores case, or a bind mount, is caught too.
  A folder that overlaps a coding agent's settings (`~/.claude`, `~/.codex`, ...) gets a
  warning: with `fs/write` there, the agent could change hooks that run on the host.
"""

import csv
import os
import stat
from collections.abc import Iterable
from pathlib import Path

REFUSED_ENV = {
    "SSH_AUTH_SOCK": "the SSH agent would let the agent sign in to servers as you",
}
SOCKET_ENV = (
    "DOCKER_HOST",
    "CONTAINER_HOST",
    "DBUS_SESSION_BUS_ADDRESS",
    "GPG_AGENT_INFO",
    "SSH_AGENT_PID",
    "XDG_RUNTIME_DIR",
    "WAYLAND_DISPLAY",
    "DISPLAY",
)
# Folders under the home folder where coding agents keep settings, hooks and skills.
AGENT_FOLDERS = (
    ".claude",
    ".codex",
    ".gemini",
    ".cursor",
    ".pi",
    ".config/opencode",
    ".config/claude",
    ".config/goose",
)
# `docker run` options that reach the host: these values are refused.
_HOST_NAMESPACES = ("--network", "--net", "--pid", "--ipc", "--uts", "--userns", "--cgroupns")


# Options whose value is the next argument, so it is not read as an option itself.
_TAKES_VALUE = {
    "-v", "--volume", "--mount", "-e", "--env", "--device", "--cap-add", "--cap-drop",
    "--security-opt", "-w", "--workdir", "--name", "--cidfile", "-u", "--user", "--entrypoint",
    "--tmpfs", "--add-host", "--dns", "-p", "--publish", "-l", "--label", "--memory",
    "--cpus", "--pids-limit", "--ulimit", "--hostname", "--platform", "--sysctl",
    *_HOST_NAMESPACES,
}  # fmt: skip


class UnsafeArgs(ValueError):
    """A `docker run` line, variable or folder the sandbox must not get."""


def host_sockets() -> list[Path]:
    """Sockets (and folders of them) on the host that reach programs outside the sandbox."""
    home = Path.home()
    found = [
        Path("/var/run/docker.sock"),
        Path("/run/docker.sock"),
        Path("/run/podman/podman.sock"),
        Path("/run/containerd/containerd.sock"),
        home / ".docker/run/docker.sock",
        home / ".colima/default/docker.sock",
        home / ".orbstack/run/docker.sock",
        home / ".rd/docker.sock",
    ]
    for name in ("SSH_AUTH_SOCK", "XDG_RUNTIME_DIR"):
        value = os.environ.get(name)
        if value and os.path.isabs(value):
            found.append(Path(value))
    return found


def _name(item: str) -> str:
    return item.partition("=")[0].strip()


def env_problems(items: Iterable[str]) -> tuple[list[str], list[str]]:
    """(refusals, warnings) for the `-e NAME[=VALUE]` items."""
    refused, warned = [], []
    for item in items:
        name = _name(item)
        if name.upper() in REFUSED_ENV:
            refused.append(
                f"-e {name}: {REFUSED_ENV[name.upper()]}, so the sandbox never gets it. Give "
                "the agent a deploy key or token of its own for what it needs."
            )
        elif name.upper() in SOCKET_ENV:
            warned.append(
                f"-e {name} names a socket on this computer, which is not shared into the "
                "sandbox; the variable alone does nothing there."
            )
    return refused, warned


def _ident(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_dev, st.st_ino


def _chain(path: Path) -> list[Path]:
    """`path` and every folder above it."""
    return [path, *path.parents]


def same(a: Path, b: Path) -> bool:
    """The same folder: by resolved path, or by device and inode."""
    if a == b:
        return True
    ia, ib = _ident(a), _ident(b)
    return ia is not None and ia == ib


def contains(folder: Path, path: Path) -> bool:
    """Is `path` the folder itself or inside it (by path, or by device and inode)?"""
    if folder == path or folder in path.parents:
        return True
    mine = _ident(folder)
    return mine is not None and any(_ident(p) == mine for p in _chain(path))


def folder_problems(
    folder: Path,
    *,
    botrbac_home: Path,
    rules_dirs: Iterable[Path] = (),
    audit_dir: Path | None = None,
    home: Path | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """(hard refusals, refusals `--unsafe-folder` overrides, warnings) for sharing `folder`.

    All paths should be resolved already."""
    home = home or Path.home().resolve()
    hard: list[str] = []
    soft: list[str] = []
    warn: list[str] = []
    for rules_dir in rules_dirs:
        if contains(folder, rules_dir):
            hard.append(f"the shared folder holds the rules folder {rules_dir}")
    if audit_dir is not None and (contains(folder, audit_dir) or contains(audit_dir, folder)):
        hard.append("keep the audit folder apart from the shared folder")
    if contains(folder, home):
        soft.append(f"the shared folder is or holds your home folder ({home})")
    if contains(folder, botrbac_home):
        soft.append(f"the shared folder is or holds botrbac's folder ({botrbac_home})")
    elif contains(botrbac_home, folder):
        soft.append(f"the shared folder is inside botrbac's folder ({botrbac_home})")
    if not contains(folder, home):
        for rel in AGENT_FOLDERS:
            agent = home / rel
            if contains(folder, agent) or contains(agent, folder):
                warn.append(
                    f"the shared folder overlaps {agent}: with fs/write there, the agent "
                    "could change that agent's settings and hooks, which run on this computer"
                )
    return hard, soft, warn


def _mount_source(value: str) -> str | None:
    fields = next(csv.reader([value]), [])
    for field in fields:
        key, sep, val = field.partition("=")
        if sep and key.strip() in ("src", "source"):
            return val
    return None


def _is_socket(path: Path) -> bool:
    try:
        return stat.S_ISSOCK(os.stat(path).st_mode)
    except OSError:
        return False


def check_source(src: str) -> None:
    """Refuse sharing a host socket (a known one by name, even before it exists), or a
    folder that holds one of the known ones that exists."""
    path = Path(src).expanduser()
    if _is_socket(path):
        raise UnsafeArgs(f"{src} is a socket on this computer; the sandbox never gets one")
    resolved = path.resolve() if path.exists() else path
    for sock in host_sockets():
        if path == sock or resolved == sock:
            raise UnsafeArgs(f"{src} is a socket on this computer; the sandbox never gets one")
        if not os.path.lexists(sock):
            continue
        if contains(resolved, sock.resolve()) or contains(path, sock):
            raise UnsafeArgs(
                f"{src} holds {sock}, which reaches a program outside the sandbox; "
                "the sandbox never gets it"
            )


def check_docker_args(args: list[str]) -> list[str]:
    """Raise `UnsafeArgs` if these `docker run` options give the sandbox anything of the
    host's beyond the folder, the rules and the audit folder. Returns `args`.

    Pass the options only, up to the image: what follows the image is the agent's command."""
    i = 0
    while i < len(args):
        arg = args[i]
        key, eq, inline = arg.partition("=")
        value = inline if eq else (args[i + 1] if i + 1 < len(args) else "")
        if arg == "--privileged" or key == "--privileged":
            raise UnsafeArgs("--privileged would give the sandbox the host's devices")
        if key in _HOST_NAMESPACES and value.split(":")[0] == "host":
            raise UnsafeArgs(f"{key} host would share the host's {key.lstrip('-')} namespace")
        if key == "--env-file":
            raise UnsafeArgs("--env-file: name each variable with -e instead")
        if key in ("-e", "--env"):
            refused, _warned = env_problems([value])
            if refused:
                raise UnsafeArgs(refused[0])
        if key == "--mount":
            src = _mount_source(value)
            if src:
                check_source(src)
        if key in ("-v", "--volume"):
            check_source(value.split(":")[0])
        if key in _TAKES_VALUE and not eq:
            i += 1
        i += 1
    return args
