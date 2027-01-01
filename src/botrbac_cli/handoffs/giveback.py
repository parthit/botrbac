"""Sending the work back: what `botrbac handoff return` packs and sends, for a person at the
keyboard and for the agent in the sandbox.

The agent in there has no login. It asks the `accept` that started it (launcher.py), and this
program, outside, packs the handoff's folder and sends it, for that one handoff. The agent gives
words, the files it says it changed and how it tested. It cannot let a file through, leave one
out, say yes, or name another handoff. Nothing leaves this computer unless the website says that
both people run this handoff freely and that this very run counts as isolated; otherwise the
person here sends it. The website looks again when it arrives.

The agent goes on running while its folder is read. So what is packed is a copy of our own:
ordinary files only, read without following a link, at any place on the way there.
"""

import contextlib
import os
import secrets
import stat
import tempfile
from collections.abc import Collection, Iterable
from pathlib import Path
from typing import Any

from .. import state
from ..api import Api
from . import brief, bundle, carry, paths
from .bundle import READ, BadBundle, Bundle
from .carry import Peer, Stopped
from .seal import BACK
from .worktree import Repo, Scratch

MAX_COPY = 1024 * 1024 * 1024
MAX_NAMES = 200_000
GIT_TIME = 120  # seconds for each step of git on a folder that an agent can still change
ALLOW = "If a file is fine as it is, add --allow-secret with its exact name."
TAKES = frozenset({"do", "note", "changed", "test", "exit"})
HERE = "It waits for the person on this computer, who can send it with: botrbac handoff return"


def no_secrets(found: Bundle, allowed: Collection[str], ways: str = ALLOW) -> None:
    secret = bundle.find(found, allowed)
    if not secret:
        return
    lines = "\n".join(f"  {finding}" for finding in secret[:40])
    raise Stopped(
        f"This looks like a key or token, so nothing was sent:\n{lines}\nTake it out. {ways}"
    )


def pack(
    scratch: Scratch,
    sent: Bundle,
    folder: Path,
    *,
    allowed: Collection[str],
    secret: Collection[str],
    leave: Collection[str] = (),
    note: str = "",
    tests: dict[str, Any] | None = None,
    claimed: tuple[str, ...] | None = None,
    ways: str = ALLOW,
) -> Bundle:
    """What changed in `folder` since it was handed over, checked. Raises what stops it."""
    scratch.tree_of(sent)
    tree, nested = scratch.folder(folder, sent.tree, leave)
    if nested:
        raise Stopped(f"{brief.one_line(nested[0])} is a git project of its own, which cannot "
                      "go back. Take it out, or name it in .gitignore")  # fmt: skip
    back = Bundle(
        sent.base, tree, scratch.patch(sent.tree, tree), title=sent.title, notes=note,
        tests=tests, may=sent.may, over=sent.tree, claimed=claimed,
    )  # fmt: skip
    changes = back.changes()
    problems = bundle.refusals(changes, allowed, secret)
    if problems:
        raise BadBundle(*problems)
    if sent.may == READ and changes:
        raise Stopped("This handoff is to look only, and files were changed. Undo that, or keep "
                      "them out with --leave-out. Notes go back with --note.")  # fmt: skip
    if not changes and not back.notes:
        raise Stopped("Nothing was changed. To send only words: --note TEXT.")
    no_secrets(back, secret, ways)
    return back


def give(
    api: Api, handoff_id: str, turn: Any, back: Bundle, to: Peer | None, run: str = ""
) -> dict[str, Any]:
    """Send it as the result of this turn. The website's answer."""
    if type(turn) is not int:
        raise Stopped("The website did not say which turn it is.")
    text = bundle.dump(back)
    upload = secrets.token_hex(16)
    carry.send(api, handoff_id, turn, BACK, text, to, upload)
    body: dict[str, Any] = {
        "id": handoff_id, "turn": turn, "upload": upload, "parts": len(carry.pieces(text)),
        "size": carry.travels(text, to is not None),
    } | ({"run": run} if run else {})  # fmt: skip
    if to is None:
        body |= {"summary": back.notes, "patch_sha256": back.patch_sha256}
        if back.claimed is not None:  # left out: they did not say. [] would say "nothing"
            body["claimed"] = list(back.claimed)
        if back.tests:
            body["tests"] = brief.clean(back.tests["command"])
    return api.handoff("return", **body)


def went(answer: dict[str, Any]) -> bool:
    """Is it with the other side? The link alone does not say: something else may wait there."""
    return answer.get("state") == "returned"


# ---- for the agent in the sandbox --------------------------------------------------------


def _words(asked: dict[str, Any]) -> tuple[str, tuple[str, ...], dict[str, Any] | None]:
    """The note, the files it says it changed, and its test: all that it may say."""
    if set(asked) - TAKES:
        raise Stopped("In this sandbox return takes --note, --changed, --test and --exit.")
    note, changed = asked.get("note") or "", asked.get("changed") or []
    test, ended = asked.get("test"), asked.get("exit")
    if (
        not isinstance(note, str)
        or not isinstance(changed, list)
        or not all(isinstance(one, str) for one in changed)
        or not (test is None or isinstance(test, str))
        or not (ended is None or type(ended) is int)
    ):
        raise Stopped("That is not how a return is asked for.")
    if ended is not None and not test:
        raise Stopped("--exit goes with --test COMMAND.")
    tests = ({"command": test} | ({} if ended is None else {"exit": ended})) if test else None
    return note, tuple(dict.fromkeys(changed)), tests


def for_agent(
    api: Api, handoff_id: str, run: str, repo: Repo, folder: Path, asked: dict[str, Any]
) -> str:
    """The agent of `run` says it is done. `repo` was found before it started. What to tell it."""
    note, changed, tests = _words(asked)
    kept = carry.record(handoff_id)
    view = carry.view(api, handoff_id, run)
    if view.get("state") not in ("accepted", "working"):
        now = brief.one_line(view.get("state"))
        raise Stopped(f"This handoff is {now}. Nothing was sent")
    if view.get("mode") != "free":
        raise Stopped(f"Nothing was sent: this does not go without a person. {HERE}")
    to = carry.other_end(api, kept, view)
    sent = bundle.load(str(kept["sent"]), allowed=kept["allow_file"], secret=kept["allow_secret"])
    with (
        state.file_lock(f".return-{handoff_id}.lock"),
        tempfile.TemporaryDirectory(prefix="botrbac-return-") as made,
        Scratch(repo, limit=GIT_TIME) as scratch,
    ):
        copy = Path(made) / "work"
        scratch.tree_of(sent)
        scratch.read(sent.tree)
        copy_files(folder, copy, [*scratch.names(sent.tree), *scratch.others(folder)])
        # What the person here let through was that file as it came, not what it is now.
        try:
            back = pack(scratch, sent, copy, allowed=(), secret=(), note=note, tests=tests,
                        claimed=changed or None, ways=HERE)  # fmt: skip
        except BadBundle as exc:
            raise Stopped(
                "\n".join(["Refused. Nothing was sent:", *exc.problems[:40], HERE])
            ) from exc
        if back.claimed is None and back.changes():
            raise Stopped("Say which files you changed, each with its own --changed FILE.")
        answer = give(api, handoff_id, view.get("turn"), back, to, run)
    if not went(answer) and answer.get("approve_url"):
        url = brief.one_line(answer["approve_url"], 500)
        return f"Not sent yet. It waits for a person's OK: {url}"
    return "Sent back."


def copy_files(top: Path, copy: Path, names: Iterable[str]) -> None:
    """Copy these files of a folder that someone may be changing. No link is followed, at any
    place in a path; a link is copied as one, and refused later like any other change to it."""
    if not {os.open, os.stat, os.readlink} <= os.supports_dir_fd:
        raise Stopped(f"This system cannot read the folder safely while the agent runs. {HERE}")
    wanted = sorted({name for name in names if not name.endswith("/")})
    if len(wanted) > MAX_NAMES:
        raise Stopped(f"There are more than {MAX_NAMES:,} files. {HERE}")
    copy.mkdir()
    left = MAX_COPY
    links: dict[str, str] = {}
    root = os.open(top, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in wanted:
            if {"", ".", ".."} & set(name.split("/")):
                raise Stopped(f"{brief.one_line(name)} is not a name in this folder.")
            with contextlib.suppress(FileNotFoundError, NotADirectoryError):
                # Gone, or something else is in its place: git sees the same in the copy.
                here = _folder_of(root, name)
                try:
                    left -= _one(here, name, copy / name, left, links)
                finally:
                    os.close(here)
    finally:
        os.close(root)
    for name, target in links.items():
        if paths.through_link(copy, name) or os.path.lexists(copy / name):
            raise _moved(name)
        (copy / name).parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, copy / name)


def _moved(name: str) -> Stopped:
    return Stopped(f"{brief.one_line(name)} changed while it was read. Nothing was sent. Try again")


def _folder_of(root: int, name: str) -> int:
    """The folder a file is in, opened step by step. NotADirectoryError at a link."""
    here = os.dup(root)
    try:
        for part in name.split("/")[:-1]:
            if not stat.S_ISDIR(os.stat(part, dir_fd=here, follow_symlinks=False).st_mode):
                raise NotADirectoryError(part)
            step = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=here)
            os.close(here)
            here = step
    except BaseException:
        os.close(here)
        raise
    return here


def _one(here: int, name: str, target: Path, left: int, links: dict[str, str]) -> int:
    """Copy one file. How many bytes it had."""
    last = name.rpartition("/")[2]
    try:
        found = os.stat(last, dir_fd=here, follow_symlinks=False)
        if stat.S_ISDIR(found.st_mode):
            return 0  # a folder took its place
        if stat.S_ISLNK(found.st_mode):
            links[name] = os.readlink(last, dir_fd=here)
            return 0
        if not stat.S_ISREG(found.st_mode):
            raise Stopped(f"{brief.one_line(name)} is not an ordinary file. Take it out")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        source = os.open(last, flags, dir_fd=here)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        raise _moved(name) from exc
    with os.fdopen(source, "rb") as file:
        opened = os.fstat(file.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise _moved(name)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            size = 0
            with target.open("xb") as out:
                while more := file.read(1024 * 1024):
                    size += len(more)
                    if size > left:
                        raise Stopped(f"The folder is larger than {MAX_COPY >> 30} GB. {HERE}")
                    out.write(more)
        except OSError as exc:
            raise _moved(name) from exc
    with contextlib.suppress(OSError):
        target.chmod(0o755 if opened.st_mode & 0o100 else 0o644)
    return size
