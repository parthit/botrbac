"""The sandbox's word that everything is in place, before the agent starts, and the check of it
from outside.

A run may be called isolated only when botrbac started it and checked. `botrbac vm run --ready
FOLDER` shares two empty files with root in the sandbox. The last step of the image's start
script, `botrbac vm ready -- COMMAND`, runs when the files are mounted, the network is closed,
the user is changed and the system call filter is on. It looks at itself, writes one line to
`said` and waits for `go`. The program outside then asks Docker or Podman, and the kernel's own
files in the sandbox, whether it is so (`confirm`), and only then lets the agent start.

The agent cannot write or fake this: the files are in /srv, which only root can open. This step
gets them open from root, and they are closed when the agent takes its place. An older image
never says it. Then the run goes on, but nothing calls it isolated.
"""

import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, cast

IN_SANDBOX = "/srv/ready"
VARIABLE = "BOTRBAC_READY"
SAID, GO = "said", "go"
SAID_FD, GO_FD = 9, 8  # as vm/entrypoint.sh opens them
CONTAINER = "container"  # its id, beside the shared folder
SHARED = "shared"
LIMIT = 60.0  # from the start of Docker to the signal
HOLD = 30.0  # how long the agent waits for the program outside
_EVERY = 0.1
_NO_CAPABILITIES = ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")
_CAPABILITIES = frozenset({"SYS_ADMIN", "NET_ADMIN"})
# Not CgroupnsMode: some Docker setups share it, and it only shows the names of groups.
_NAMESPACES = ("NetworkMode", "PidMode", "IpcMode", "UTSMode", "UsernsMode")
OLD_IMAGE = "its image did not say that all was in place. Build it again (docs/sandbox-vm.md)"


# ---- in the sandbox ----------------------------------------------------------------------


def _loose(status: str) -> str:
    """What a process still may do that the agent must not, from its /proc status, or ""."""
    lines = [line.split(":", 1) for line in status.splitlines() if ":" in line]
    values = {name: value.split() for name, value in lines}
    users = values.get("Uid") or ["0"]
    if len(users) != 4 or len(set(users)) != 1 or users[0] == "0":
        return "the agent does not run as a user of its own"
    if any(int((values.get(name) or ["1"])[0], 16) for name in _NO_CAPABILITIES):
        return "the agent has rights of the sandbox's own root"
    if values.get("NoNewPrivs") != ["1"] or values.get("Seccomp") != ["2"]:
        return "the filter for system calls is not on"
    return ""


def _inside(command: list[str]) -> str:
    """Why this is not in place, seen from where the agent will be, or ""."""
    if why := _loose(Path("/proc/self/status").read_text(encoding="utf-8")):
        return why
    if [name for _, name in socket.if_nameindex()] != ["lo"]:
        return "the agent has a way to the network of its own"
    with contextlib.suppress(PermissionError):
        os.listdir("/srv")
        return "the agent can open the folder with the rules"
    if shutil.which(command[0]) is None:
        return f"there is no program {command[0]} in it"
    return ""


def run(command: list[str]) -> int:
    """Say that all is in place, wait for the program outside, then become `command`."""
    if not command:
        print("botrbac vm ready: give a command after --", file=sys.stderr)
        return 2
    try:
        why = _inside(command)
        os.write(SAID_FD, (json.dumps({"pid": os.getpid(), "why": why}) + "\n").encode())
        end = time.monotonic() + HOLD
        while not why and time.monotonic() < end and not os.pread(GO_FD, 1, 0):
            time.sleep(_EVERY)
    except (OSError, ValueError) as exc:  # not said, so not called isolated
        print(f"botrbac vm ready: {exc}", file=sys.stderr)
    for fd in (SAID_FD, GO_FD):
        with contextlib.suppress(OSError):
            os.close(fd)
    try:
        os.execvp(command[0], command)  # noqa: S606 - the sandbox's own command line
    except OSError as exc:
        print(f"botrbac: cannot start {command[0]}: {exc.strerror}", file=sys.stderr)
        return 127 if isinstance(exc, FileNotFoundError) else 126


# ---- outside -----------------------------------------------------------------------------


def make(folder: Path) -> None:
    """The files for one run, in a folder that only this user can enter."""
    (folder / SHARED).mkdir()
    for name in (SAID, GO):
        (folder / SHARED / name).touch()


def let_go(folder: Path) -> None:
    (folder / SHARED / GO).write_text("go\n", encoding="utf-8")


def confirm(
    folder: Path, engine: str, shares: dict[str, Path], ended: threading.Event, limit: float = LIMIT
) -> str:
    """Wait for the signal, then look from outside. Why the run is not isolated, or "".
    `shares`: what the sandbox gets of this computer, by its place in there. All else that it
    gets must be under /srv/. `ended` stops the wait."""
    end = time.monotonic() + limit
    said, container = folder / SHARED / SAID, folder / CONTAINER
    while True:
        try:
            line, name = said.read_text(encoding="utf-8"), container.read_text(encoding="utf-8")
        except (OSError, ValueError):
            line = name = ""
        if line.endswith("\n") and name:
            break
        if ended.wait(_EVERY):
            return "it ended before everything was in place"
        if time.monotonic() > end:
            return OLD_IMAGE
    try:
        told = cast("dict[str, Any]", json.loads(line))
        if told["why"]:
            return str(told["why"])
        return _outside(engine, name.strip(), int(told["pid"]), shares)
    except (OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError):
        return "it could not be checked from outside"


def _ask(*line: str) -> str:
    done = subprocess.run(list(line), capture_output=True, timeout=10, check=True)  # noqa: S603
    return done.stdout.decode("utf-8", "replace")


def _outside(engine: str, container: str, pid: int, shares: dict[str, Path]) -> str:
    known = cast(
        "list[dict[str, Any]]",
        json.loads(_ask(engine, "inspect", "--type", "container", container)),
    )
    if why := _wide(known[0], shares):
        return why
    # The kernel's own files, read by root in there. The agent has not started yet.
    look = [engine, "exec", "--user", "0:0", container, "/bin/cat"]
    if why := _loose(_ask(*look, f"/proc/{pid}/status")):
        return why
    links = _ask(*look, f"/proc/{pid}/net/dev").splitlines()[2:]
    if [line.split(":")[0].strip() for line in links] != ["lo"]:
        return "the agent has a way to the network of its own"
    mounts = [line.split() for line in _ask(*look, "/proc/self/mountinfo").splitlines()]
    work = [m[m.index("-") + 1] for m in mounts if m[4] == "/work"]
    if not work or not work[-1].startswith("fuse"):
        return "the work's folder is not behind the file rules"
    return ""


def _wide(found: dict[str, Any], shares: dict[str, Path]) -> str:
    """What the container got of this computer that it must not have, or ""."""
    from .vm import ROOT_CAPABILITIES

    host = found["HostConfig"]
    if found["State"]["Running"] is not True:
        return "it is not running"
    if host.get("Privileged") is not False:
        return "it is privileged"
    if any(str(host.get(n) or "").startswith(("host", "container:", "ns:")) for n in _NAMESPACES):
        return "it shares a part of this computer's own system"
    extra = {str(name).removeprefix("CAP_") for name in host.get("CapAdd") or []}
    if not extra <= _CAPABILITIES | set(ROOT_CAPABILITIES):
        return "its root has more rights than it needs"
    if not any(str(o).startswith("no-new-privileges") for o in host.get("SecurityOpt") or []):
        return "programs in it could gain rights"
    places = {str(mount["Destination"]): str(mount["Source"]) for mount in found["Mounts"]}
    for place, source in places.items():
        # Docker Desktop writes its own name for this computer's disk before the path.
        if place in shares and not source.endswith(str(shares[place])):
            return f"another folder than the right one is at {place}"
        if place not in shares and not place.startswith("/srv/"):
            return f"it has a folder of this computer at {place}"
    return "" if set(shares) <= set(places) else "a folder it needs is missing"
