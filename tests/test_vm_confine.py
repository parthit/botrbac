"""`botrbac vm confine`: what the seccomp filter decides; the agent never starts without it.

tests/test_vm_sandbox.py installs the real filter in a child process and makes real system calls.
That child is not traced, and it can only show what one kernel does on one machine type. Here the
BPF program is run by a small interpreter, for both machine types, and `apply()`/`run()` are
called in-process with libc's `prctl` replaced by a recorder: installing the real filter would
confine the test runner itself.
"""

import ctypes
import errno
import struct

import pytest

from botrbac_cli.sandbox import confine

ALLOW = 0x7FFF0000
EPERM = 0x00050000 | errno.EPERM
ENOSYS = 0x00050000 | errno.ENOSYS

# Numbers the filter must not touch (read, write, execve, socket) on each machine type.
HARMLESS = {"x86_64": (0, 1, 59, 41), "aarch64": (63, 64, 221, 198)}
CLONE_THREAD_FLAGS = 0x00010000 | 0x00000100 | 0x00000800  # CLONE_THREAD | VM | SIGHAND


def evaluate(insns: list[tuple[int, int, int, int]], nr: int, arch: int, arg0: int = 0) -> int:
    """Run a classic-BPF seccomp program over one system call, as the kernel would."""
    data = struct.pack("=iIQ6Q", nr, arch, 0, arg0, 0, 0, 0, 0, 0)
    acc, pc = 0, 0
    for _ in range(len(insns) + 1):  # no backward jumps in BPF: this many steps is enough
        code, jt, jf, k = insns[pc]
        pc += 1
        if code == 0x20:  # BPF_LD | BPF_W | BPF_ABS
            acc = struct.unpack_from("=I", data, k)[0]
        elif code == 0x15:  # BPF_JMP | BPF_JEQ | BPF_K
            pc += jt if acc == k else jf
        elif code == 0x35:  # BPF_JGE
            pc += jt if acc >= k else jf
        elif code == 0x45:  # BPF_JSET
            pc += jt if acc & k else jf
        elif code == 0x06:  # BPF_RET
            return k
        else:
            raise AssertionError(f"instruction {code:#x} is not one the filter uses")
    raise AssertionError("the program did not return")


@pytest.mark.parametrize("machine", ["x86_64", "aarch64"])
def test_the_filter_refuses_namespaces_and_mounts_and_nothing_else(machine: str) -> None:
    arch, nr = confine.ARCHES[machine]
    insns = confine.program(machine)
    for name in confine._DENIED:
        assert evaluate(insns, nr[name], arch) == EPERM, name
    # Every table entry is decided on: a number added to ARCHES but not to the filter would
    # otherwise pass silently.
    for name, number in nr.items():
        if name not in ("clone", "clone3"):
            assert evaluate(insns, number, arch) == EPERM, name
    for number in HARMLESS[machine]:
        assert evaluate(insns, number, arch) == ALLOW, number


@pytest.mark.parametrize("machine", ["x86_64", "aarch64"])
def test_clone_is_allowed_for_threads_and_refused_for_any_new_namespace(machine: str) -> None:
    arch, nr = confine.ARCHES[machine]
    insns = confine.program(machine)
    assert evaluate(insns, nr["clone"], arch, CLONE_THREAD_FLAGS) == ALLOW
    assert evaluate(insns, nr["clone"], arch, 0) == ALLOW  # fork
    for bit in range(64):
        flag = 1 << bit
        if flag & confine.CLONE_NEW_FLAGS:
            assert evaluate(insns, nr["clone"], arch, flag) == EPERM, hex(flag)
            assert evaluate(insns, nr["clone"], arch, flag | CLONE_THREAD_FLAGS) == EPERM
    # clone3 hides its flags behind a pointer: ENOSYS, so libc falls back to clone.
    assert evaluate(insns, nr["clone3"], arch) == ENOSYS


def test_every_clone_new_flag_clone_can_carry_is_in_the_mask() -> None:
    import os

    # The kernel's numbers (include/uapi/linux/sched.h), written out: which of them `os`
    # names depends on the C library Python was built against, so the count is not asked.
    kernel = {
        "CLONE_NEWNS": 0x00020000,
        "CLONE_NEWCGROUP": 0x02000000,
        "CLONE_NEWUTS": 0x04000000,
        "CLONE_NEWIPC": 0x08000000,
        "CLONE_NEWUSER": 0x10000000,
        "CLONE_NEWPID": 0x20000000,
        "CLONE_NEWNET": 0x40000000,
    }
    for name, flag in kernel.items():
        assert flag & confine.CLONE_NEW_FLAGS, name
        assert getattr(os, name, flag) == flag, name
    # And whatever this Python names beyond those, so a new namespace kind is noticed.
    for name in [n for n in dir(os) if n.startswith("CLONE_NEW")]:
        flag = getattr(os, name)
        if flag & 0xFF:
            # CLONE_NEWTIME (0x80) sits in the bits clone(2) reads as the exit signal, so only
            # unshare and clone3 can ask for it, and the filter refuses both outright.
            assert name == "CLONE_NEWTIME"
            continue
        assert flag & confine.CLONE_NEW_FLAGS, name


@pytest.mark.parametrize("machine", ["x86_64", "aarch64"])
def test_another_abi_cannot_reach_the_same_system_calls(machine: str) -> None:
    arch, nr = confine.ARCHES[machine]
    insns = confine.program(machine)
    other = next(a for m, (a, _) in confine.ARCHES.items() if a != arch)
    i386 = 0x40000003
    for foreign in (other, i386):
        # Under another ABI even a harmless number is refused: its numbers mean other calls.
        assert evaluate(insns, HARMLESS[machine][0], foreign) == EPERM
        assert evaluate(insns, nr["unshare"], foreign) == EPERM
    # x32: the native arch value, with bit 30 set in the number.
    assert evaluate(insns, 0x40000000 | HARMLESS[machine][0], arch) == EPERM
    assert evaluate(insns, 0x40000000 | nr["mount"], arch) == EPERM


def test_docker_names_for_the_machine_types_get_the_same_filter() -> None:
    assert confine.program("amd64") == confine.program("x86_64")
    assert confine.program("arm64") == confine.program("aarch64")
    assert confine.program("x86_64") != confine.program("aarch64")


# -- apply() and run(), with prctl recorded --------------------------------------------------


class FakeLibc:
    """Stands in for `ctypes.CDLL(None)`: records prctl calls and the filter handed over."""

    def __init__(self, results: dict[int, int] | None = None, err: int = 0) -> None:
        self.results = results or {}
        self.err = err
        self.calls: list[int] = []
        self.filters: list[list[tuple[int, int, int, int]]] = []

    def prctl(self, option: int, arg2, arg3, *rest) -> int:  # noqa: ANN001
        self.calls.append(option)
        if option == confine._PR_SET_SECCOMP:
            assert arg2 == confine._SECCOMP_MODE_FILTER
            # struct sock_fprog { unsigned short len; struct sock_filter *filter; }
            prog = arg3._obj
            raw = ctypes.string_at(prog.filter, prog.len * 8)
            self.filters.append([struct.unpack_from("=HBBI", raw, i * 8) for i in range(prog.len)])
        result = self.results.get(option, 0)
        if result != 0:
            ctypes.set_errno(self.err)
        return result


@pytest.fixture
def libc(monkeypatch: pytest.MonkeyPatch) -> FakeLibc:
    fake = FakeLibc()
    monkeypatch.setattr(confine.ctypes, "CDLL", lambda *a, **kw: fake)
    return fake


@pytest.fixture
def execs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    started: list[list[str]] = []
    monkeypatch.setattr(confine.os, "execvp", lambda file, argv: started.append([file, *argv]))
    return started


@pytest.mark.parametrize("machine", ["x86_64", "aarch64"])
def test_apply_gives_the_kernel_the_program_after_no_new_privs(
    libc: FakeLibc, machine: str
) -> None:
    confine.apply(machine)
    # An unprivileged process may only install a filter once it can gain no privileges.
    assert libc.calls == [confine._PR_SET_NO_NEW_PRIVS, confine._PR_SET_SECCOMP]
    [handed_over] = libc.filters
    assert handed_over == confine.program(machine)
    arch, nr = confine.ARCHES[machine]
    assert evaluate(handed_over, nr["setns"], arch) == EPERM


def test_apply_raises_when_the_kernel_refuses_either_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for failing, text in (
        (confine._PR_SET_NO_NEW_PRIVS, "PR_SET_NO_NEW_PRIVS"),
        (confine._PR_SET_SECCOMP, "PR_SET_SECCOMP"),
    ):
        fake = FakeLibc({failing: -1}, err=errno.EINVAL)
        monkeypatch.setattr(confine.ctypes, "CDLL", lambda *a, fake=fake, **kw: fake)
        with pytest.raises(OSError, match=text) as raised:
            confine.apply("x86_64")
        assert raised.value.errno == errno.EINVAL
    # After a refused NO_NEW_PRIVS the filter is not attempted at all.
    fake = FakeLibc({confine._PR_SET_NO_NEW_PRIVS: -1}, err=errno.EPERM)
    monkeypatch.setattr(confine.ctypes, "CDLL", lambda *a, **kw: fake)
    with pytest.raises(OSError):
        confine.apply("x86_64")
    assert fake.calls == [confine._PR_SET_NO_NEW_PRIVS]


def test_apply_on_an_unknown_machine_installs_nothing(libc: FakeLibc) -> None:
    with pytest.raises(confine.Unsupported, match="riscv64"):
        confine.apply("riscv64")
    assert libc.calls == []


def test_run_starts_the_command_only_after_the_filter_is_on(
    libc: FakeLibc, execs: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(confine.platform, "machine", lambda: "aarch64")
    order: list[str] = []
    monkeypatch.setattr(
        confine.os, "execvp", lambda file, argv: order.append(f"exec after {len(libc.calls)}")
    )
    confine.run(["claude", "--print", "hi"])
    assert order == ["exec after 2"]
    assert libc.filters == [confine.program("aarch64")]


def test_run_passes_the_command_line_through_unchanged(
    libc: FakeLibc, execs: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(confine.platform, "machine", lambda: "x86_64")
    confine.run(["sh", "-c", "echo $HOME; rm -rf x"])
    assert execs == [["sh", "sh", "-c", "echo $HOME; rm -rf x"]]


def test_run_without_a_command_does_nothing(
    libc: FakeLibc, execs: list[list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert confine.run([]) == 2
    assert "give a command" in capsys.readouterr().err
    assert libc.calls == [] and execs == []


@pytest.mark.parametrize(
    ("machine", "results", "said"),
    [
        ("riscv64", {}, "no seccomp filter for 'riscv64'"),
        ("x86_64", {confine._PR_SET_NO_NEW_PRIVS: -1}, "PR_SET_NO_NEW_PRIVS"),
        ("x86_64", {confine._PR_SET_SECCOMP: -1}, "PR_SET_SECCOMP"),
    ],
)
def test_run_refuses_to_start_the_agent_without_the_filter(
    monkeypatch: pytest.MonkeyPatch,
    execs: list[list[str]],
    capsys: pytest.CaptureFixture[str],
    machine: str,
    results: dict[int, int],
    said: str,
) -> None:
    fake = FakeLibc(results, err=errno.EACCES)
    monkeypatch.setattr(confine.ctypes, "CDLL", lambda *a, **kw: fake)
    monkeypatch.setattr(confine.platform, "machine", lambda: machine)
    assert confine.run(["claude"]) == 1
    err = capsys.readouterr().err
    assert "not starting the agent" in err and said in err
    assert execs == []


def test_run_refuses_where_libc_has_no_prctl(
    monkeypatch: pytest.MonkeyPatch, execs: list[list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    """macOS and Windows: no prctl to call. The agent must not start unconfined there either."""
    monkeypatch.setattr(confine.ctypes, "CDLL", lambda *a, **kw: object())
    monkeypatch.setattr(confine.platform, "machine", lambda: "arm64")
    assert confine.run(["claude"]) == 1
    assert "not starting the agent" in capsys.readouterr().err
    assert execs == []
