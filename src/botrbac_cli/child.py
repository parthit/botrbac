"""Running another program in this terminal: an agent, a container."""

import os
import signal
import subprocess
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path

# How long the program gets to end by itself after a stop that did not come from the
# keyboard, before each firmer request.
GRACE = 3.0


def call(
    command: Sequence[str], env: Mapping[str, str] | None = None, cwd: Path | None = None
) -> int:
    """subprocess.call, except that Ctrl-C is left to the program.

    The terminal sends Ctrl-C to both. Many agents take it as "stop this answer" and go
    on, but subprocess.call would kill them a moment later.

    A SIGINT from anywhere else (`kill -INT`, a supervisor) means that the run should end,
    and may have reached only this process. It is not passed on, since the program may have
    got it too and would take the second one as "quit now". The program is asked to end if
    it has not done so in a moment."""
    before = signal.getsignal(signal.SIGINT)
    ended = threading.Event()
    program: subprocess.Popen[bytes] | None = None

    def interrupted(_signal: int, _frame: object) -> None:
        if not _from_keyboard() and program is not None:
            threading.Thread(target=_end, args=(program, ended), daemon=True).start()

    if before is not signal.SIG_IGN:
        # A handler that does nothing, not SIG_IGN: the program would start with that one.
        signal.signal(signal.SIGINT, interrupted)
    try:
        program = subprocess.Popen(command, env=env, cwd=cwd)  # noqa: S603 - no shell; the caller's list
        return program.wait()
    finally:
        ended.set()
        signal.signal(signal.SIGINT, before)


def _end(program: "subprocess.Popen[bytes]", ended: threading.Event) -> None:
    for ask in (program.terminate, program.kill):
        if ended.wait(GRACE):
            return
        ask()


def _from_keyboard() -> bool:
    """Whether a SIGINT can be Ctrl-C: this process is in front in a terminal that turns
    Ctrl-C into a signal (an agent that reads the key itself switches that off)."""
    if os.name != "posix":
        return True
    import termios

    try:
        terminal = os.open("/dev/tty", os.O_RDONLY | os.O_NOCTTY)
    except OSError:
        return False
    try:
        local_flags = termios.tcgetattr(terminal)[3]
        return os.tcgetpgrp(terminal) == os.getpgrp() and bool(local_flags & termios.ISIG)
    except (OSError, termios.error):
        return False
    finally:
        os.close(terminal)
