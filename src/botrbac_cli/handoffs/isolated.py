"""Telling the website where the agent of a handoff runs, for as long as that is true.

"Isolated" is said only after the sandbox signalled that all is in place and this program checked
it from outside (sandbox/ready.py). The website forgets it by itself after two minutes, so it is
said again every half minute while the run lasts, and taken back when the run ends for any reason.
When a run is not isolated, one line here says why, and the run goes on.
"""

import contextlib
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx

from .. import state
from ..api import ApiError, NotLoggedIn
from ..sandbox import ready, vm
from . import launcher

EVERY = 30.0
RETRY = 5.0
LAST_TRIES = (0.0, 1.0, 3.0, 8.0)  # seconds before each try to take it back


def say(api: Any, handoff_id: str, inside: bool) -> bool | None:
    """Whether the website took it: None when it did not get there and may be tried again."""
    checks = {"sandbox": inside, "role": True, "network_limited": inside}
    try:
        api.handoff("where", id=handoff_id, isolated=inside, checks=checks)
    except ApiError as exc:
        return None if exc.status >= 500 or exc.status == 429 else False
    except NotLoggedIn:
        return False
    except (httpx.HTTPError, OSError):
        return None
    return True


@contextlib.contextmanager
def watched(api: Any, handoff_id: str, folder: Path, talk: Path) -> Iterator[Path]:
    """The folder for `vm run --ready`. While this lasts the website says "isolated", from the
    moment the run is checked."""
    outer = state.home_path() / "handoff-ready"
    outer.mkdir(exist_ok=True, mode=0o700)
    private = Path(tempfile.mkdtemp(prefix="run-", dir=outer))
    ready.make(private)
    ended, told = threading.Event(), threading.Event()
    late: list[str] = []

    def watch() -> None:
        shares = {vm.RAW_IN_SANDBOX: folder.resolve(), launcher.IN_SANDBOX: talk.resolve()}
        why = ready.confirm(private, vm._engine(None) or "docker", shares, ended)
        if why == ready.OLD_IMAGE or ended.is_set():
            late.append(why)  # the agent has the screen by now: said when it is done
        elif why:
            _tell(why)
        with contextlib.suppress(OSError):
            ready.let_go(private)
        if why:
            say(api, handoff_id, False)
            return
        while not ended.is_set():
            told.set()  # before it is sent: when only the answer is lost, it is still taken back
            took = say(api, handoff_id, True)
            if took is False:
                return  # the handoff is over, or this computer was disconnected
            ended.wait(EVERY if took else RETRY)

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    try:
        yield private
    finally:
        ended.set()
        thread.join(15)
        for why in filter(None, late):
            _tell(why)
        for pause in LAST_TRIES if told.is_set() else ():
            time.sleep(pause)
            if say(api, handoff_id, False) is not None:
                break
        shutil.rmtree(private, ignore_errors=True)


def _tell(why: str) -> None:
    print(f"botrbac: this run is not called isolated: {why}.", file=sys.stderr, flush=True)
