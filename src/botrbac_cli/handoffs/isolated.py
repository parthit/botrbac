"""Telling the website where the agent of a handoff runs, for as long as that is true.

"Isolated" is said only after the sandbox signalled that all is in place and this program checked
it from outside (sandbox/ready.py). The website forgets it by itself after two minutes, so it is
said again every half minute while the run lasts, and taken back when the run ends for any reason.
When a run is not isolated, one line here says why, and the run goes on.

Each run has a random name. A run outside the sandbox says that it is there too, for as long as it
lasts: while it is, no other run of the same handoff is called isolated. What an agent in the
sandbox says goes to the website with the name of its run, so another agent on this computer does
not pass for it.
"""

import contextlib
import secrets
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx

from .. import state
from ..api import ApiError, NotLoggedIn
from ..sandbox import ready, vm
from . import launcher

EVERY = 30.0
RETRY = 5.0
LAST_TRIES = (0.0, 1.0, 3.0, 8.0)  # seconds before each try to say that it is over


def name() -> str:
    return secrets.token_hex(16)


def say(api: Any, handoff_id: str, inside: bool, run: str, over: bool = False) -> bool | None:
    """Whether the website took it: None when it did not get there and may be tried again."""
    checks = {"sandbox": inside, "role": True, "network_limited": inside}
    more = {"over": True} if over else {}
    try:
        api.handoff("where", id=handoff_id, isolated=inside, checks=checks, run=run, **more)
    except ApiError as exc:
        return None if exc.status >= 500 or exc.status == 429 else False
    except NotLoggedIn:
        return False
    except (httpx.HTTPError, OSError):
        return None
    return True


def _again_and_again(
    api: Any, handoff_id: str, inside: bool, run: str, ended: threading.Event
) -> None:
    while not ended.is_set():
        took = say(api, handoff_id, inside, run)
        if took is False:
            return  # the handoff is over, another run took its place, or no login any more
        ended.wait(EVERY if took else RETRY)


@contextlib.contextmanager
def _until_over(api: Any, handoff_id: str, run: str, work: Callable[[], None],
                ended: threading.Event) -> Iterator[None]:  # fmt: skip
    """`work` in the background while this lasts, then the website hears that the run is over."""
    say(api, handoff_id, False, run)  # before it starts: it takes the place of an older one
    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    try:
        yield
    finally:
        ended.set()
        thread.join(15)
        for pause in LAST_TRIES:
            time.sleep(pause)
            if say(api, handoff_id, False, run, over=True) is not None:
                break


@contextlib.contextmanager
def outside(api: Any, handoff_id: str) -> Iterator[None]:
    """While an agent runs that is not in the sandbox."""
    run, ended = name(), threading.Event()

    def work() -> None:
        ended.wait(RETRY)  # it was said just now, but perhaps did not get there
        _again_and_again(api, handoff_id, False, run, ended)

    with _until_over(api, handoff_id, run, work, ended):
        yield


@contextlib.contextmanager
def watched(api: Any, handoff_id: str, folder: Path, talk: Path, run: str) -> Iterator[Path]:
    """The folder for `vm run --ready`. While this lasts the website says "isolated", from the
    moment the run is checked."""
    outer = state.home_path() / "handoff-ready"
    outer.mkdir(exist_ok=True, mode=0o700)
    private = Path(tempfile.mkdtemp(prefix="run-", dir=outer))
    ready.make(private)
    ended = threading.Event()
    late: list[str] = []

    def work() -> None:
        shares = {vm.RAW_IN_SANDBOX: folder.resolve(), launcher.IN_SANDBOX: talk.resolve()}
        why = ready.confirm(private, vm._engine(None) or "docker", shares, ended)
        if why == ready.OLD_IMAGE or ended.is_set():
            late.append(why)  # the agent has the screen by now: said when it is done
        elif why:
            _tell(why)
        with contextlib.suppress(OSError):
            ready.let_go(private)
        _again_and_again(api, handoff_id, not why, run, ended)

    try:
        with _until_over(api, handoff_id, run, work, ended):
            yield private
    finally:
        for why in filter(None, late):
            _tell(why)
        shutil.rmtree(private, ignore_errors=True)


def _tell(why: str) -> None:
    print(f"botrbac: this run is not called isolated: {why}.", file=sys.stderr, flush=True)
