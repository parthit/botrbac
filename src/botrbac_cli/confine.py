"""A seccomp filter for the agent in the sandbox: no namespaces, no mounts (prototype).

Mounting the rules-checked filesystem needs CAP_SYS_ADMIN in the container, and Docker's default
seccomp profile lets every process in a container with that capability call `unshare`,
`setns`, `mount` and `clone` with new namespaces, even after it drops its own capabilities. A
new user namespace would give the agent a full set of capabilities inside it: no path to the
shared folder that we know of, but far more kernel to attack than it needs.

So before the agent starts, `botrbac vm confine -- cmd` installs a filter on itself, which every
process it then starts inherits and none can remove. The filter refuses (EPERM):

- `unshare`, `setns`, `clone` with any CLONE_NEW* flag, and `clone3` (ENOSYS instead, so C
  libraries fall back to `clone`, whose flags the filter can read);
- `mount`, `umount2`, `pivot_root` and the new mount API (`open_tree`, `move_mount`, `fsopen`,
  `fsconfig`, `fsmount`, `fspick`, `mount_setattr`);
- any system call made through another ABI (32-bit `int 0x80`, x32), whose numbers differ.

Only x86-64 and arm64 (Apple silicon under Docker Desktop) are known; elsewhere `confine`
refuses to start the agent rather than start it without the filter.
"""

import ctypes
import errno
import os
import platform
import struct
import sys

# struct seccomp_data: int nr; u32 arch; u64 instruction_pointer; u64 args[6]
_NR, _ARCH, _ARG0_LOW = 0, 4, 16

_BPF_LD_W_ABS = 0x20
_BPF_JEQ_K = 0x15
_BPF_JGE_K = 0x35
_BPF_JSET_K = 0x45
_BPF_RET_K = 0x06
_RET_ALLOW = 0x7FFF0000
_RET_ERRNO = 0x00050000

_PR_SET_NO_NEW_PRIVS = 38
_PR_SET_SECCOMP = 22
_SECCOMP_MODE_FILTER = 2

_X32_BIT = 0x40000000
# CLONE_NEWNS | NEWCGROUP | NEWUTS | NEWIPC | NEWUSER | NEWPID | NEWNET
CLONE_NEW_FLAGS = 0x00020000 | 0x02000000 | 0x04000000 | 0x08000000 | 0x10000000
CLONE_NEW_FLAGS |= 0x20000000 | 0x40000000

_DENIED = (
    "unshare", "setns", "mount", "umount2", "pivot_root", "open_tree", "move_mount", "fsopen",
    "fsconfig", "fsmount", "fspick", "mount_setattr",
)  # fmt: skip

# audit arch, then system call numbers (arm64 uses the generic table).
ARCHES: dict[str, tuple[int, dict[str, int]]] = {
    "x86_64": (
        0xC000003E,
        {"clone": 56, "pivot_root": 155, "mount": 165, "umount2": 166, "unshare": 272,
         "setns": 308, "open_tree": 428, "move_mount": 429, "fsopen": 430, "fsconfig": 431,
         "fsmount": 432, "fspick": 433, "clone3": 435, "mount_setattr": 442},
    ),
    "aarch64": (
        0xC00000B7,
        {"umount2": 39, "mount": 40, "pivot_root": 41, "unshare": 97, "clone": 220,
         "setns": 268, "open_tree": 428, "move_mount": 429, "fsopen": 430, "fsconfig": 431,
         "fsmount": 432, "fspick": 433, "clone3": 435, "mount_setattr": 442},
    ),
}  # fmt: skip
ARCHES["amd64"] = ARCHES["x86_64"]
ARCHES["arm64"] = ARCHES["aarch64"]


class Unsupported(RuntimeError):
    """No filter for this machine."""


def program(machine: str) -> list[tuple[int, int, int, int]]:
    """The BPF program as (code, jt, jf, k), for one machine type."""
    if machine not in ARCHES:
        raise Unsupported(f"no seccomp filter for {machine!r} (x86_64 and arm64 are supported)")
    audit_arch, nr = ARCHES[machine]
    checks = [nr[name] for name in _DENIED]
    # Instructions before the three returns at the end; jumps are counted from the next one.
    body: list[tuple[int, int, int, int | str]] = [
        (_BPF_LD_W_ABS, 0, 0, _ARCH),
        (_BPF_JEQ_K, 0, -1, audit_arch),  # -1: jump to EPERM when false
        (_BPF_LD_W_ABS, 0, 0, _NR),
        (_BPF_JGE_K, -1, 0, _X32_BIT),
        *[(_BPF_JEQ_K, -1, 0, n) for n in checks],
        (_BPF_JEQ_K, -2, 0, nr["clone3"]),  # -2: ENOSYS
        (_BPF_JEQ_K, 0, -3, nr["clone"]),  # -3: ALLOW when not clone
        (_BPF_LD_W_ABS, 0, 0, _ARG0_LOW),
        (_BPF_JSET_K, -1, -3, CLONE_NEW_FLAGS),
    ]
    n = len(body)
    targets = {-3: n, -1: n + 1, -2: n + 2}  # ALLOW, EPERM, ENOSYS

    def rel(i: int, jump: int) -> int:
        offset = targets[jump] - (i + 1) if jump < 0 else jump
        assert 0 <= offset < 256
        return offset

    out = [(code, rel(i, jt), rel(i, jf), int(k)) for i, (code, jt, jf, k) in enumerate(body)]
    out += [
        (_BPF_RET_K, 0, 0, _RET_ALLOW),
        (_BPF_RET_K, 0, 0, _RET_ERRNO | errno.EPERM),
        (_BPF_RET_K, 0, 0, _RET_ERRNO | errno.ENOSYS),
    ]
    return out


def apply(machine: str | None = None) -> None:
    """Install the filter on this process (and so on everything it starts). Linux only."""
    insns = program(machine or platform.machine())
    raw = b"".join(struct.pack("=HBBI", *insn) for insn in insns)
    buf = ctypes.create_string_buffer(raw, len(raw))

    class SockFprog(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]

    prog = SockFprog(len(insns), ctypes.cast(buf, ctypes.c_void_p))
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_NO_NEW_PRIVS)")
    if libc.prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, ctypes.byref(prog), 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_SECCOMP)")


def run(command: list[str]) -> int:
    """Apply the filter, then become `command`. Refuses to run it without the filter."""
    if not command:
        print("botrbac vm confine: give a command after --", file=sys.stderr)
        return 2
    try:
        apply()
    except (Unsupported, OSError, AttributeError) as exc:
        print(f"botrbac vm confine: not starting the agent: {exc}", file=sys.stderr)
        return 1
    os.execvp(command[0], command)  # noqa: S606 - the sandbox's own command line
