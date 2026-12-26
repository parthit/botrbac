"""Running another program in this terminal: an agent, a container."""

import signal
import subprocess
from collections.abc import Mapping, Sequence


def call(command: Sequence[str], env: Mapping[str, str] | None = None) -> int:
    """subprocess.call, except that Ctrl-C is left to the program.

    The terminal sends Ctrl-C to both. Many agents take it as "stop this answer" and go
    on, but subprocess.call would kill them a moment later."""
    before = signal.getsignal(signal.SIGINT)
    if before is not signal.SIG_IGN:
        # A handler that does nothing, not SIG_IGN: the program would start with that one.
        signal.signal(signal.SIGINT, lambda _signal, _frame: None)
    try:
        return subprocess.Popen(command, env=env).wait()  # noqa: S603 - no shell; the caller's list
    finally:
        signal.signal(signal.SIGINT, before)
