"""A time limit for `botrbac check` that ends in a refusal.

An agent gives its hook a time limit too (60 seconds in Claude Code, Codex and Gemini CLI),
and most let the call through when it passes. So the check stops itself long before that.

Two clocks, because one is not enough. A signal interrupts Python code, a long regular
expression and a blocked read, and the check ends with an ordinary refusal. When the process
is stuck in a call that no signal ends (a dead network disk, a locked database), a second
thread writes the refusal itself and ends the process. Windows has only the second.
"""

import os
import signal
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import FrameType

SECONDS = 15.0
# After the first clock: time for the refusal it raised to be written.
GRACE = 5.0


class OutOfTime(BaseException):
    """Not an Exception: the code it interrupts must not catch it and carry on."""


def _raise(_signum: int, _frame: FrameType | None) -> None:
    raise OutOfTime


@contextmanager
def limit(refusal: Callable[[], tuple[str, str, int]]) -> Iterator[None]:
    """Run the body for at most SECONDS. `refusal` gives what to write to stdout and
    stderr and the exit code, for the thread that ends the process."""
    finished = threading.Lock()  # taken by whichever ends first: the body or the thread
    stop = threading.Event()

    def give_up() -> None:
        if stop.wait(SECONDS + GRACE) or not finished.acquire(blocking=False):
            return
        code = 2
        try:
            # Straight to the files: another thread may hold the lock of sys.stdout.
            out, err, code = refusal()
            for number, text in ((1, out), (2, err)):
                if text:
                    os.write(number, text.encode())
        finally:
            os._exit(code)

    threading.Thread(target=give_up, daemon=True, name="botrbac-deadline").start()
    alarm = hasattr(signal, "SIGALRM") and threading.current_thread() is threading.main_thread()
    before = signal.signal(signal.SIGALRM, _raise) if alarm else None
    try:
        if alarm:
            signal.setitimer(signal.ITIMER_REAL, SECONDS)
        yield
    finally:
        if alarm:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, before)
        if not finished.acquire(blocking=False):
            threading.Event().wait()  # the thread is ending the process
        stop.set()
