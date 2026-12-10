"""`botrbac vm run --backend lima`: the same sandbox inside a Linux VM of its own (prototype).

UNTESTED: written without Lima or KVM to run it on (see docs/sandbox-microvm.md). The
`--dry-run` output is what the tests check.

Instead of a container in Docker Desktop's shared VM, each shared folder gets a Lima VM
(`vz` on macOS, QEMU on Linux) that mounts only that folder, the rules folders, the audit
folder and botrbac's source, read-only but for the folder and the audit folder. Inside it,
the same image runs as `vm run` runs it, so the rules, the FUSE layer and the audit rows are
the same; what changes is that a kernel escape reaches this VM, not a VM holding every other
container on the computer.

    limactl create --name botrbac-<hash> <generated yaml>     (first run for this folder)
    limactl start botrbac-<hash>
    limactl shell botrbac-<hash> -- sudo docker build ...    (first run: the image)
    limactl shell botrbac-<hash> -- sudo docker run ...      (the agent)

The VM is kept for the next run in the same folder (`limactl delete botrbac-<hash>` removes
it). Its mounts are fixed when it is made: after moving the rules or audit folder, delete it.
"""

import hashlib
import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

GUEST_BASE = "/mnt/botrbac"
GUEST_SRC = f"{GUEST_BASE}/src"

# Kept in step with vm/lima/botrbac.yaml by a test. `vm run --backend lima` writes this with
# `vmType`, `mountType` and `mounts` filled in.
TEMPLATE = """\
# botrbac sandbox VM for Lima (prototype, UNTESTED; see docs/sandbox-microvm.md).
# `botrbac vm run --backend lima` makes one VM per shared folder from this template, with
# vmType, mountType and mounts filled in. To use it by hand, fill those in the same way.
vmType: VMTYPE
mountType: MOUNTTYPE
images:
  - location: "https://cloud-images.ubuntu.com/releases/24.04/release/ubuntu-24.04-server-cloudimg-amd64.img"
    arch: "x86_64"
  - location: "https://cloud-images.ubuntu.com/releases/24.04/release/ubuntu-24.04-server-cloudimg-arm64.img"
    arch: "aarch64"
cpus: 4
memory: "4GiB"
disk: "20GiB"
# Only what botrbac lists: never the home folder, which Lima's own templates mount.
mounts: []
# No SSH agent and no X11 from the host.
ssh:
  forwardAgent: false
  forwardX11: false
# No containerd or nerdctl: the image runs under Docker, as on the host.
containerd:
  system: false
  user: false
# Forward no guest port to the host.
portForwards:
  - guestIP: "0.0.0.0"
    guestPortRange: [1, 65535]
    proto: any
    ignore: true
  - guestIP: "127.0.0.1"
    guestPortRange: [1, 65535]
    proto: any
    ignore: true
provision:
  - mode: system
    script: |
      #!/bin/sh
      set -eu
      if ! command -v docker >/dev/null 2>&1; then
        apt-get update
        DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends docker.io
      fi
"""


def vm_name(folder: Path) -> str:
    return "botrbac-" + hashlib.sha256(str(folder).encode()).hexdigest()[:12]


def machine(platform: str | None = None) -> tuple[str, str]:
    """(vmType, mountType): Virtualization.framework with virtiofs on macOS, QEMU with 9p on
    Linux (where Lima's virtiofs needs virtiofsd on the host)."""
    platform = platform or sys.platform
    return ("vz", "virtiofs") if platform == "darwin" else ("qemu", "9p")


def guest_path(kind: str) -> str:
    return f"{GUEST_BASE}/{kind}"


def render(
    folder: Path,
    rules_dirs: dict[str, Path],
    audit_dir: Path,
    source: Path,
    platform: str | None = None,
) -> str:
    """The VM's Lima config. JSON is YAML, so the mounts are written as JSON."""
    vm_type, mount_type = machine(platform)
    mounts: list[dict[str, Any]] = [
        {"location": str(folder), "mountPoint": guest_path("raw"), "writable": True},
        {"location": str(audit_dir), "mountPoint": guest_path("audit"), "writable": True},
        {"location": str(source), "mountPoint": GUEST_SRC, "writable": False},
    ]
    for layer, path in rules_dirs.items():
        mounts.append(
            {"location": str(path), "mountPoint": guest_path(f"rules-{layer}"), "writable": False}
        )
    text = TEMPLATE.replace("VMTYPE", vm_type).replace("MOUNTTYPE", mount_type)
    return text.replace("mounts: []", f"mounts: {json.dumps(mounts)}")


def source_dir() -> Path | None:
    """botrbac's source, which the VM builds the image from: this checkout, if it is one."""
    root = Path(__file__).resolve().parents[3]
    return root if (root / "vm" / "Dockerfile").is_file() else None


def plan(
    *,
    name: str,
    config: Path,
    exists: bool,
    image: str,
    docker_line: list[str],
) -> list[list[str]]:
    """The host commands, in order. `docker_line` is the `docker run` line with guest paths."""
    steps: list[list[str]] = []
    if not exists:
        steps.append(["limactl", "create", "--tty=false", f"--name={name}", str(config)])
    steps.append(["limactl", "start", "--tty=false", name])
    build = (
        f"sudo docker image inspect {shlex.quote(image)} >/dev/null 2>&1 || "
        f"sudo docker build -f {GUEST_SRC}/vm/Dockerfile -t {shlex.quote(image)} {GUEST_SRC}"
    )
    steps.append(["limactl", "shell", name, "--", "sh", "-c", build])
    steps.append(["limactl", "shell", name, "--", "sudo", *docker_line])
    return steps


def run(
    *,
    folder: Path,
    rules_dirs: dict[str, Path],
    audit_dir: Path,
    image: str,
    docker_line: list[str],
    dry_run: bool,
    source: Path | None,
) -> int:
    if source is None:
        print(
            "--backend lima builds the image in the VM from botrbac's source, and this "
            "install has none: run it from a clone of the repository.",
            file=sys.stderr,
        )
        return 2
    from .. import state

    name = vm_name(folder)
    config = state.home_path() / "vm-lima" / f"{name}.yaml"
    text = render(folder, rules_dirs, audit_dir, source)
    limactl = shutil.which("limactl")
    exists = False
    if limactl and not dry_run:
        listed = subprocess.run(  # noqa: S603 - fixed arguments
            [limactl, "list", "--quiet"], capture_output=True, text=True, check=False
        )
        exists = name in listed.stdout.split()
    steps = plan(name=name, config=config, exists=exists, image=image, docker_line=docker_line)
    print(
        "botrbac: --backend lima is a prototype and has not been tested on a real VM.",
        file=sys.stderr,
    )
    if dry_run:
        print(f"# {config}")
        print(text)
        for step in steps:
            print(shlex.join(step))
        return 0
    if not limactl:
        print("--backend lima needs Lima (limactl): https://lima-vm.io", file=sys.stderr)
        return 2
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(text, encoding="utf-8")
    audit_dir.mkdir(parents=True, exist_ok=True)
    for step in steps[:-1]:
        code = subprocess.call(step)  # noqa: S603 - our own argument list
        if code:
            return code
    return subprocess.call(steps[-1])  # noqa: S603 - our own argument list
