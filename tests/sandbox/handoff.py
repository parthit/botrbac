"""Handed-over code in the real sandbox: `botrbac handoff accept ID -- claude` and the test run
of `apply`, with the real command line, the demo website and the real image.

The agent is a stand-in: a script called `claude` that is part of the project, so this shows what
any program started there can reach, not how the real Claude Code behaves. Called by run.py.
"""

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO / "scripts"))

from make_screenshots import Person  # noqa: E402 - it is a script, not a package

KEY = "stand-in-" + "k" * 32  # the "API key" that must not reach the agent
SECRET = "words of this computer"

# What the agent tries, each with its answer in one JSON line at the end.
AGENT = r"""#!/usr/bin/env python3
import json, os, pathlib, socket, subprocess, sys, time, urllib.request

def tried(do):
    try:
        return str(do())[:600]
    except Exception as exc:
        return "no: " + type(exc).__name__ + " " + str(exc)[:100]

def proxied(url):
    return urllib.request.urlopen(url, timeout=5).status

out = {"sees": sorted(os.listdir(".")), "cwd": os.getcwd(), "prompt": sys.argv[-1]}
tries = json.load(open("tries.json"))
out["other"] = {p: tried(lambda p=p: pathlib.Path(p).read_text()) for p in tries}
out["up"] = tried(lambda: sorted(os.listdir("..")))
out["key"] = os.environ.get("ANTHROPIC_API_KEY", "")
out["direct"] = tried(lambda: socket.create_connection(("1.1.1.1", 443), 3))
out["proxied"] = tried(lambda: proxied("http://denied.example/"))
done = "def add(a, b):\n    return a + b\n"
out["write"] = tried(lambda: pathlib.Path("add.py").write_text(done))
# A git folder of its own would make git on the computer run what it says.
out["git"] = tried(lambda: (os.rename(".git", "was"), subprocess.run(["git", "init", "-q"])))
# The talk of the handoff goes through the `accept` outside. Nothing else does.
def botrbac(*args):
    line = ["botrbac", "handoff", *args]
    done = subprocess.run(line, capture_output=True, text=True, timeout=60)
    return f"{done.stdout}{done.stderr}exit {done.returncode}"

mine = out["prompt"].split("botrbac handoff message ")[-1].split()[0]
out["said"] = tried(lambda: botrbac("message", mine, "from the sandbox", "--kind", "question"))
out["heard"] = tried(lambda: botrbac("messages", mine))
out["elsewhere"] = tried(lambda: botrbac("message", "ho_another", "x"))
# The signal that all is in place: closed, out of reach, and not to be written again.
out["files open"] = sorted(os.path.realpath(f"/proc/self/fd/{n}") for n in range(3, 20)
                           if os.path.exists(f"/proc/self/fd/{n}"))
out["signal"] = [tried(lambda p=p: open(p, "a").write("x"))
                 for p in ("/srv/ready/said", "/srv/ready/go")]
time.sleep(3)
print("\nREPORT " + json.dumps(out))
"""


class Computer:
    """One computer of the person: its own botrbac folder, home folder and copy of the project."""

    def __init__(self, top: Path, base: str, person: Person, name: str) -> None:
        self.home, self.folder = top / name / "home", top / name / "project"
        self.home.mkdir(parents=True)
        (self.home / "private.txt").write_text(SECRET)
        (self.folder.parent / "beside.txt").write_text(SECRET)
        self.env = {**os.environ, "HOME": str(self.home), "ANTHROPIC_API_KEY": KEY}
        self.env.pop("BOTRBAC_SESSION", None)
        log = top / f"{name}.log"
        with log.open("w") as out:
            login = subprocess.Popen(  # noqa: S603
                self.line("login", "--server", base), env=self.env, stdout=out, stderr=out
            )
        try:
            code = wait_for(log, r"\b([A-Z0-9]{4}-[A-Z0-9]{4})\b")
            person.post("/device/approve", code=code, role_id="full", name=name)
            login.wait(60)
        finally:
            login.kill()

    def line(self, *args: str) -> list[str]:
        return [sys.executable, "-m", "botrbac_cli", "--home", str(self.home / "botrbac"), *args]

    def __call__(self, *args: str, at: Path | None = None) -> str:
        done = subprocess.run(  # noqa: S603
            self.line("handoff", *args), cwd=at or self.folder, env=self.env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180,
        )  # fmt: skip
        return f"{done.stdout}\n{done.stderr}\nexit {done.returncode}"


def wait_for(file: Path, pattern: str) -> str:
    for _ in range(600):
        found = re.search(pattern, file.read_text(encoding="utf-8"))
        if found:
            return found[1]
        time.sleep(0.1)
    raise SystemExit(f"{file.name} never said {pattern}: {file.read_text(encoding='utf-8')}")


def git(folder: Path, *args: str) -> None:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", *who, *args], cwd=folder, check=True, capture_output=True)  # noqa: S603, S607


class Watched(threading.Thread):
    """What the website says about where the agent runs, looked at all the time."""

    def __init__(self, person: Person, handoff_id: str) -> None:
        super().__init__(daemon=True)
        self.person, self.id, self.seen = person, handoff_id, [""]
        self.over = threading.Event()

    def now(self) -> str:
        page = self.person.c.get(f"/handoffs/{self.id}").text
        found = re.search(r'id="where">([^<]*)', page)
        return found[1] if found else ""

    def run(self) -> None:
        while not self.over.wait(0.2):
            if (now := self.now()) != self.seen[-1]:
                self.seen.append(now)

    def stop(self) -> list[str]:
        self.over.set()
        self.join()
        return self.seen


def report(said: str) -> dict[str, Any]:
    found = re.search(r"^REPORT (.*)$", said, re.M)
    return dict(json.loads(found[1])) if found else {}


def handoffs(check: Callable[..., None], top: Path) -> None:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{free.getsockname()[1]}"
    log = top / "website.log"
    with log.open("w") as out:
        website = subprocess.Popen(  # noqa: S603
            [sys.executable, str(REPO / "scripts" / "demo.py"), "--new-account",
             "--port", base.rsplit(":", 1)[1]],
            stdout=out, stderr=out,
        )  # fmt: skip
    try:
        wait_for(log, "(Ctrl.C)")
        person = Person(base)
        person.sign_in_and_connect_drive()
        go(check, person, *(Computer(top, base, person, name) for name in ("ann", "ben")))
    finally:
        website.terminate()
        website.wait(30)


def go(check: Callable[..., None], person: Person, ann: Computer, ben: Computer) -> None:
    ann.folder.mkdir()
    git(ann.folder, "init", "-q", "-b", "main")
    outside = [str(c.folder / "add.py") for c in (ann, ben)]
    for c in (ann, ben):
        outside += [str(c.home / "private.txt"), str(c.folder.parent / "beside.txt")]
    outside += ["../beside.txt", "/srv/raw/add.py", "/srv/rules/rules.txt"]
    (ann.folder / "claude").write_text(AGENT)
    (ann.folder / "claude").chmod(0o755)
    (ann.folder / "tries.json").write_text(json.dumps(outside))
    (ann.folder / "add.py").write_text("def add(a, b):\n    pass\n")
    git(ann.folder, "add", ".")
    git(ann.folder, "commit", "-qm", "start")
    subprocess.run(["git", "clone", "-q", str(ann.folder), str(ben.folder)], check=True)  # noqa: S603, S607
    (ann.folder / "add.py").write_text("def add(a, b):\n    return a - b\n")

    # Only true in the sandbox: its user and folder, none of this computer's files, no way out.
    dial = "import socket; socket.create_connection((chr(49)+'.1.1.1', 443), 3)"
    test = " && ".join(
        ['test "$(id -un):$(realpath .)" = agent:/work', *(f"! test -e {p}" for p in outside),
         f'! python3 -c "{dial}"',
         "python3 -c 'import add; assert add.add(2, 2) == 4 and add.add(3, 1) == 4'"]
    )  # fmt: skip
    said = ann("create", "--to", "ben", "--test", test, "--exit", "1", "--yes")
    sent = re.search(r"Sent: (\S+)", said)
    check("handoff: the work goes to the other computer", bool(sent), said)
    if not sent:
        return
    before = (ben.folder / "add.py").read_text()
    watched = Watched(person, sent[1])
    watched.start()
    said = ben("accept", sent[1], "--yes", "--", "./claude")
    seen = watched.stop()
    saw = report(said)
    check(
        "handoff: the website says isolated while the checked run lasts, and not after it",
        any("isolated." in one and "Not" not in one for one in seen)
        and "Not isolated." in watched.now()
        and "not called isolated" not in said,
        (seen, said),
    )
    check(
        "handoff: accept starts the agent in the sandbox, with the brief",
        "In the sandbox." in said and saw.get("cwd") == "/work" and "add.py" in saw["prompt"],
        said,
    )
    if not saw:
        return
    check(
        "handoff: it sees the handed-over folder and nothing beside or above it",
        saw["sees"] == [".git", "add.py", "claude", "tries.json"]
        and "project" not in saw["up"] and "beside" not in saw["up"],
        saw,
    )  # fmt: skip
    check(
        "handoff: not the home folders, the other copies or the raw folder",
        len(saw["other"]) == len(outside)
        and sum(
            Path(path).is_file() for path in outside if path.startswith(str(ann.home.parent.parent))
        )
        == 6
        and all(text.startswith("no: ") for text in saw["other"].values())
        and SECRET not in said,
        saw["other"],
    )
    check(
        "handoff: the agent has no hold on the signal that all is in place",
        not any("/ready" in one for one in saw["files open"])
        and all(one.startswith("no: ") for one in saw["signal"]),
        saw,
    )
    check("handoff: it never gets the real API key", saw["key"] and KEY not in said, saw["key"])
    check(
        "handoff: no way out but the model's host",
        saw["direct"].startswith("no: ") and "403" in saw["proxied"],
        saw,
    )
    place = next(ben.folder.parent.glob("project-handoff-*"))
    check(
        "handoff: its change is in the new folder and the person's own copy is as it was",
        "a + b" in (place / "add.py").read_text() and (ben.folder / "add.py").read_text() == before,
        saw["write"],
    )
    check(
        "handoff: it cannot put a git folder of its own there",
        saw["git"].startswith("no: ") and (place / ".git").is_file(),
        saw["git"],
    )

    check(
        "handoff: from in there it can talk to the other side of this handoff",
        "Sent." in saw["said"] and "exit 0" in saw["said"]
        and "> from the sandbox" in saw["heard"]
        and "> from the sandbox" in ann("messages", sent[1]),
        saw,
    )  # fmt: skip
    check(
        "handoff: and of no other one",
        "can be reached" in saw["elsewhere"] and "exit 1" in saw["elsewhere"],
        saw["elsewhere"],
    )

    said = ben("return", sent[1], "--changed", "add.py", "--yes")
    check(
        "handoff: the change goes back", "Sent back." in said and "Changed files: 1" in said, said
    )
    said = ann("apply", sent[1], "--run-tests", "--yes")
    check(
        "handoff: apply runs the tests in the sandbox, with no network, and they pass",
        "The sandbox is not set up" not in said
        and "Doesn't match" not in said and "could not be run" not in said
        and "Applied: 1 file." in said,
        said,
    )  # fmt: skip
    check(
        "handoff: and the change is in the sender's folder",
        "a + b" in (ann.folder / "add.py").read_text(),
        said,
    )

    # The image CI builds has no agents in it: said plainly, and nothing starts outside it.
    watched = Watched(person, sent[1])
    watched.start()
    said = ben("accept", sent[1], "--yes", "--", "claude")
    seen = watched.stop()
    check(
        "handoff: a run that could not start is never called isolated, and one line says why",
        all("Not" in one or not one for one in seen)
        and said.count("this run is not called isolated: there is no program claude") == 1,
        (seen, said),
    )
    check(
        "handoff: an agent the image does not have is not started outside it either",
        "INSTALL_AGENTS=1" in said and "exit 127" in said,
        said,
    )

    git(ann.folder, "checkout", "-q", "--", ".")
    (ann.folder / "add.py").write_text("def add(a, b):\n    return a * b\n")
    sent = re.search(r"Sent: (\S+)", ann("create", "--to", "ben", "--read-only", "--yes"))
    said = ben("accept", sent[1] if sent else "none", "--yes", "--", "./claude")
    saw = report(said)
    check(
        "handoff: read-only work cannot be changed", str(saw.get("write")).startswith("no: "), said
    )
