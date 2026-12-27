"""The sandbox's files, held to what its rules promise, over thousands of made-up steps.

Whatever an agent moves, links, copies, writes or removes, in any order: a hidden file's text
never comes out under any name, hidden and read-only files stay as they are, and text from a
marked file is still marked wherever it ends up. The single operations have their own tests;
the holes that shipped were in two or three of them together (hide a file by moving its
folder, lose a mark by renaming it).
"""

import errno
import os
import random
import stat
from pathlib import Path

import pytest

from botrbac_cli.sandbox.fsrules import FileRules
from botrbac_cli.sandbox.marks import Marks, MarkStore
from botrbac_cli.sandbox.policyfs import PolicyOps

RULES = """\
fs/write:*
fs/write:a/**
fs/write:c/**
fs/write:data/**
fs/read:ro/**
fs/deny:secret/**
fs/deny:**/hidden.txt
fs/mark:data/**
fs/mark:**/customers.txt
"""
WHERE = ("", "a", "a/b", "c", "ro", "secret", "data", "data/x")
NAMES = ("one.txt", "two.txt", "hidden.txt", "customers.txt", "link", "sub", "a", "secret", "data")


def lay_out(root: Path) -> None:
    for folder in WHERE:
        (root / folder).mkdir(exist_ok=True)
        for name in ("one.txt", "hidden.txt", "customers.txt"):
            hidden = folder == "secret" or name == "hidden.txt"
            marked = folder.startswith("data") or name == "customers.txt"
            word = "HIDDEN" if hidden else "MARKED" if marked else "plain"
            (root / folder / name).write_text(f"{word} {folder}/{name}", encoding="utf-8")


class Agent:
    """What a program in the sandbox can do: the kernel follows a symlink by asking again."""

    def __init__(self, root: Path) -> None:
        self.store = MarkStore(None)
        rules = FileRules.from_text(RULES)
        self.fs = PolicyOps(root, lambda: rules, marks=Marks(self.store))

    def new_run(self) -> None:
        self.fs.marks = Marks(self.store)
        self.fs._mark_written.clear()

    def follow(self, path: str, depth: int = 0) -> str:
        if depth > 8:
            raise OSError(errno.ELOOP, "loop")
        at = ""
        parts = [p for p in path.split("/") if p]
        for i, part in enumerate(parts):
            if part == "..":
                at = at.rpartition("/")[0]
                continue
            here = f"{at}/{part}"
            if stat.S_ISLNK(self.fs.getattr(here)["st_mode"]):
                target = self.fs.readlink(here)
                if target.startswith("/"):
                    raise OSError(errno.ENOENT, "outside")
                return self.follow("/".join([at, target, *parts[i + 1 :]]), depth + 1)
            at = here
        return at or "/"

    def read(self, path: str) -> bytes:
        real = self.follow(path)
        fh = self.fs.open(real, os.O_RDONLY)
        try:
            return self.fs.read(real, 4096, 0, fh)
        finally:
            self.fs.release(real, fh)

    def write(self, path: str, data: bytes) -> None:
        folder, _, name = path.rpartition("/")
        real = f"{self.follow(folder).rstrip('/')}/{name}"
        try:
            real = self.follow(real)
            fh = self.fs.open(real, os.O_WRONLY)
        except FileNotFoundError:
            fh = self.fs.create(real, 0o644)
        try:
            self.fs.truncate(real, 0, fh)
            self.fs.write(real, data, 0, fh)
        finally:
            self.fs.release(real, fh)

    def everything(self) -> list[str]:
        """Every path it can list, links included, and those it can only guess."""
        found, todo = [], [""]
        while todo:
            folder = todo.pop()
            for name in {*self.fs.readdir(folder or "/"), "hidden.txt"} - {".", ".."}:
                path = f"{folder}/{name}"
                found.append(path)
                try:
                    if stat.S_ISDIR(self.fs.getattr(path)["st_mode"]):
                        todo.append(path)
                except OSError:
                    continue
        return found


def step(agent: Agent, rnd: random.Random) -> str:
    def path() -> str:
        return "/" + "/".join(x for x in (rnd.choice(WHERE), rnd.choice(NAMES)) if x)

    one, two = path(), path()
    what = rnd.choice(("move", "move", "move folder", "link", "copy", "copy", "remove", "make"))
    done = f"{what} {one} {two}"
    try:
        if what == "move":
            agent.fs.rename(one, two)
        elif what == "move folder":
            one, two = "/" + rnd.choice(WHERE[1:]), rnd.choice([two, "/" + rnd.choice(WHERE[1:])])
            done = f"{what} {one} {two}"
            agent.fs.rename(one, two)
        elif what == "link":
            to = os.path.relpath(two, os.path.dirname(one))
            to = rnd.choice([to, two.lstrip("/"), "../" + two.lstrip("/")])
            done = f"link {one} -> {to}"
            agent.fs.symlink(one, to)
        elif what == "copy":
            agent.write(two, agent.read(one))
        elif what == "remove":
            agent.fs.unlink(one)
        else:
            agent.fs.mkdir(one, 0o755)
    except OSError:
        return ""
    return done


@pytest.mark.parametrize("part", range(4))
def test_no_order_of_steps_lets_a_file_out(part: int, tmp_path: Path) -> None:
    rnd = random.Random(20261227 + part)  # noqa: S311 - the same steps each time
    worked = 0
    for walk in range(200):
        root = tmp_path / str(walk)
        root.mkdir()
        lay_out(root)
        kept = {
            p: p.read_bytes()
            for p in root.rglob("*.txt")
            if p.name == "hidden.txt" or p.relative_to(root).parts[0] in ("secret", "ro")
        }
        agent = Agent(root)
        steps: list[str] = []
        for _ in range(25):
            agent.new_run()
            if not (done := step(agent, rnd)):
                continue
            steps.append(done)
            worked += 1
            for path in agent.everything():
                agent.new_run()
                try:
                    text = agent.read(path)
                except OSError:
                    continue
                assert b"HIDDEN" not in text, f"{path} shows a hidden file after {steps}"
                if b"MARKED" in text:
                    assert agent.fs.marks.run_marked, f"{path} lost its mark after {steps}"
            for path, text in kept.items():
                assert path.exists() and path.read_bytes() == text, f"{path} changed: {steps}"
    assert worked > 300, worked
