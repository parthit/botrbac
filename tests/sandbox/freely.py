"""Run freely with the real sandbox: two people, two computers, the real app and image.

The sender lets their side run anywhere. The receiver leaves the form as it stands: Isolated. The
agent is a stand-in script, no model. The person who receives the work types `accept`; from there on
nobody presses or types anything, but where a line below says so. Called by run.py.
"""

import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO))

from tests.journeys.world import Computer, Person, world  # noqa: E402 - from the repo's root

ROUNDS = 3
WAITS = "Waits for you: it does not run isolated."
# part.txt says which part of the proof a run in the sandbox is. Outside it there is one.
AGENT = r"""#!/usr/bin/env python3
import os, pathlib, subprocess, sys, time

ID = sys.argv[-1].split("botrbac handoff message ")[-1].split()[0]

def botrbac(*args):
    done = subprocess.run(["botrbac", "handoff", *args], capture_output=True, text=True)
    return f"{done.stdout}{done.stderr}".strip(), done.returncode

def say(text, who="AGENT", kind="question"):
    said, code = botrbac("message", ID, text, "--kind", kind)
    print(f"{who} says {text!r}: {' '.join(said.split())} (exit {code})", flush=True)
    return code

def hear(words):
    for _ in range(240):
        said, code = botrbac("messages", ID)
        if words in said:
            print(f"AGENT hears {words!r}", flush=True)
            return
        time.sleep(0.5)
    sys.exit(f"AGENT never heard {words!r}: {said}")

def back(body, note):
    pathlib.Path("add.py").write_text(f"def add(a, b):\n    return {body}\n")
    said, code = botrbac("return", "--note", note, "--changed", "add.py")
    print(f"AGENT returns {body!r}: {' '.join(said.split())} (exit {code})", flush=True)

if not os.environ.get("BOTRBAC_HANDOFF_TALK"):
    say("asked outside the sandbox", "PLAIN")
    hear("the plain one may end") if pathlib.Path("beside.txt").exists() else None
    sys.exit()
part = pathlib.Path("part.txt").read_text().strip()
for n in range(ROUNDS):
    say(f"{part} question {n}")
    hear(f"{part} answer {n}")
if part == "work":
    back("b + a + 0", "First go")
    hear("Shorter, please")
    say("work: like a + b?")
    back("a + b", "Second go")
if part == "stop":
    hear("stop comes now")
    for _ in range(120):
        if say("after stop"):
            break
        time.sleep(0.5)
    back("a + b", "After stop")
if part == "beside":
    hear("there is a second window")
    say("beside the plain one", kind="message")
    back("a + b", "Beside")
    hear("the plain one may end")
    time.sleep(3)
    say("after the plain one", kind="message")
""".replace("ROUNDS", str(ROUNDS))


def git(folder: Path, *args: str) -> None:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", *who, *args], cwd=folder, check=True, capture_output=True)  # noqa: S603, S607


class Run(threading.Thread):
    """`accept ID -- claude` in a window of its own."""

    def __init__(self, his: Computer, copy: Path, handoff: str, *how: str, program: str) -> None:
        super().__init__(daemon=True)
        self.said = ""
        line = his.line("handoff", "accept", handoff, *how, "--", program)
        self.program = subprocess.Popen(  # noqa: S603 - our own program
            line, cwd=copy, env=his.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True,
        )  # fmt: skip
        self.start()

    def run(self) -> None:
        assert self.program.stdout is not None
        for line in self.program.stdout:
            self.said += line
        self.program.wait()

    def until(self, words: str) -> bool:
        """Whether it printed this, in time."""
        for _ in range(900):
            if words in self.said or not self.is_alive():
                break
            time.sleep(0.1)
        return words in self.said

    def end(self) -> str:
        self.join(150)
        if self.is_alive():
            self.program.terminate()
            self.join(30)
        return self.said

    def lines(self) -> str:
        """What the agent itself printed."""
        return "\n".join(line for line in self.said.splitlines() if re.match("AGENT|PLAIN", line))


def talk(hers: Computer, handoff: str, part: str) -> bool:
    """The sender's side answers each question once it is there. Whether all came."""
    return all(
        heard(hers, handoff, f"> {part} question {n}")
        and "Sent." in hers.run("handoff", "message", handoff, f"{part} answer {n}")
        for n in range(ROUNDS)
    )


def by_agent(hers: Computer, *args: str) -> str:
    """The command as an agent on her computer runs it: her hook is asked first, and nobody is at
    the keyboard. The last line it printed, or the hook's refusal."""
    call = {"tool_name": "Bash", "tool_input": {"command": shlex.join(["botrbac", *args])},
            "hook_event_name": "PreToolUse", "cwd": str(hers.folder)}  # fmt: skip
    asked = hers.run("check", "--agent", "claude-code", typed=json.dumps(call), code=None)
    print(f"  Ann's agent: {call['tool_input']['command']}")
    if hers.ended or '"deny"' in asked:
        print(f"    her hook: {asked.strip()}")
        return asked
    said = hers.run(*args, code=None).strip().splitlines()[-1]
    print(f"    her hook lets it through. {said} (exit {hers.ended})")
    return said


def heard(hers: Computer, handoff: str, words: str) -> bool:
    for _ in range(180):
        if words in hers.run("handoff", "messages", handoff):
            return True
        time.sleep(0.5)
    return False


def half(who: Person, link: str, **place: str) -> None:
    """Sharing, Run freely: this person's half, as the form stands but for `place`."""
    page = f"/handoffs/with/{link}"
    action, fields = who.form(page, page)
    who.send(page, action, {**fields, "free": "on", **place})


class Pair:
    """The two people, their computers and their copies of one project."""

    def __init__(self, ann: Person, ben: Person, hers: Computer, his: Computer) -> None:
        self.ann, self.ben, self.hers, self.his = ann, ben, hers, his
        self.project, self.copy = hers.folder / "project", his.folder / "project"
        self.project.mkdir()
        git(self.project, "init", "-q", "-b", "main")
        (self.project / "claude").write_text(AGENT)
        (self.project / "claude").chmod(0o755)
        (self.project / ".gitignore").write_text("part.txt\nbeside.txt\n")
        (self.project / "add.py").write_text("def add(a, b):\n    pass\n")
        git(self.project, "add", ".")
        git(self.project, "commit", "-qm", "start")
        line = ["git", "clone", "-q", str(self.project), str(self.copy)]
        subprocess.run(line, check=True)  # noqa: S603

    def given(self, part: str, *how: str) -> tuple[str, Path]:
        """Ann hands work over and presses Send; Ben types accept. The id and its folder."""
        (self.project / "add.py").write_text(f"def add(a, b):\n    return a - b  # {part}\n")
        said = self.hers.ask("handoff", "create", "--to", self.ben.email, "--note", part, *how,
                             answers="y", cwd=self.project)  # fmt: skip
        found = re.search(r"^(?:Sent|Ready): (\S+)$", said, re.M)
        assert found, said
        if "It waits for your OK" in said:
            page = f"/handoffs/{found[1]}"
            self.ann.press(page, f"{page}/send")
        said = self.his.ask("handoff", "accept", found[1], answers="y", cwd=self.copy)
        place = Path(said.split("The work is in ")[1].splitlines()[0])
        (place / "part.txt").write_text(f"{part}\n")
        return found[1], place

    def run(self, handoff: str) -> Run:
        return Run(self.his, self.copy, handoff, program="./claude")

    def plain(self, handoff: str, place: Path) -> Run:
        return Run(self.his, self.copy, handoff, "--no-sandbox", program=str(place / "claude"))

    def shown(self, handoff: str) -> str:
        return self.his.run("handoff", "show", handoff)


def freely(check: Callable[..., None], top: Path) -> None:
    with world() as w:
        ann, ben = w.person("ann"), w.person("ben")
        link = ann.pair(ben)
        hers, his = Computer(top, "ann-pc"), Computer(top, "ben-pc")
        hers.log_in(ann, "full")
        his.log_in(ben, "full")
        # `accept` asks for the key before it uses the sandbox, and the plain agent runs botrbac.
        his.env["ANTHROPIC_API_KEY"] = "stand-in"
        his.env["PATH"] = os.pathsep.join([str(Path(sys.executable).parent), his.env["PATH"]])
        half(ann, link, where="any", warned="on")
        half(ben, link)
        pair = Pair(ann, ben, hers, his)
        his.run("hooks", "install", "claude-code", "--user", "--allow-unguarded")
        there_and_back(check, pair)
        stop(check, pair)
        two_windows(check, pair)


def there_and_back(check: Callable[..., None], pair: Pair) -> None:
    hers, his = pair.hers, pair.his
    one, place = pair.given("talk", "--not-sealed")
    run = pair.run(one)
    came = talk(hers, one, "talk")
    said = run.end()
    check(
        f"freely: in the sandbox, {ROUNDS} questions and {ROUNDS} answers go with no tap",
        came and run.lines().count(": Sent. (exit 0)") == ROUNDS
        and f"AGENT hears 'talk answer {ROUNDS - 1}'" in said,
        said,
    )  # fmt: skip
    print(run.lines())

    said = his.run("handoff", "message", one, "the run is over", "--kind", "question")
    shown = pair.shown(one)
    check(
        "freely: when that run ends the next message waits for a person, and show says why",
        "Not sent yet. It waits for a person's OK" in said and WAITS in shown
        and "the run is over" not in hers.run("handoff", "messages", one),
        (said, shown),
    )  # fmt: skip
    print(f"  {said.strip()}\n  show: {WAITS}")

    run = pair.plain(one, place)
    said, shown = run.end(), pair.shown(one)
    check(
        "freely: a plain agent on the same handoff stays Ask me, and show says why",
        "The sandbox is not used: --no-sandbox." in said
        and "Not sent yet. It waits for a person's OK" in run.lines()
        and WAITS in shown and WAITS in pair.ben.words(f"/handoffs/{one}")
        and "outside the sandbox" not in hers.run("handoff", "messages", one),
        (said, shown),
    )  # fmt: skip
    print(run.lines())

    (place / "part.txt").write_text("work\n")
    run = pair.run(one)
    came = talk(hers, one, "work") and heard(hers, one, "returned the work")
    again = by_agent(hers, "handoff", "again", one, "--note", "Shorter, please")
    came = came and heard(hers, one, "> work: like a + b?")
    said = run.end()
    check(
        "freely: again: talk, result, Ann's agent sends it back, second result, with no tap",
        came and len(re.findall(r"AGENT returns .*: Sent back\. \(exit 0\)", said)) == 2
        and again == "Sent back to them." and "State: returned" in hers.run("handoff", "show", one),
        (said, again),
    )  # fmt: skip
    print(run.lines())
    before = (pair.project / "add.py").read_text()
    refused = by_agent(hers, "handoff", "apply", one)
    said = hers.ask("handoff", "apply", one, answers="y", cwd=pair.project)
    check(
        "freely: only `apply`, typed by the sender, puts it in their folder, and it matches",
        "is for the person" in refused and "a - b" in before and "\nMatches\n" in said
        and (pair.project / "add.py").read_text() == "def add(a, b):\n    return a + b\n",
        said,
    )  # fmt: skip
    log = pair.ben.activity()
    check("freely: Activity has where it ran and that it was sent back",
          "runs in the sandbox" in log and "runs outside the sandbox" in log
          and "went back for changes" in log and "came back with a result" in log,
          log[:3000])  # fmt: skip


def stop(check: Callable[..., None], pair: Pair) -> None:
    one, _place = pair.given("stop", "--sealed", "--to-computer", pair.his.id)
    run = pair.run(one)
    came = talk(pair.hers, one, "stop")
    pair.hers.run("handoff", "message", one, "stop comes now")
    came = came and run.until("AGENT hears 'stop comes now'")
    pair.ann.press(f"/handoffs/{one}", f"/handoffs/{one}/act", having={"action": "stop"})
    said = run.end()
    check(
        "freely: sealed goes the same way; after Stop the next message and return are refused",
        came and re.search(r"'after stop': .*\(exit 1\)", said) is not None
        and re.search(r"AGENT returns .*\(exit 1\)", said) is not None
        and "is cancelled. Nothing was sent" in said
        and "State: cancelled" in pair.hers.run("handoff", "show", one),
        said,
    )  # fmt: skip
    print(run.lines())


def two_windows(check: Callable[..., None], pair: Pair) -> None:
    """A second window with a plain agent on the same handoff, while the sandboxed one runs."""
    one, place = pair.given("beside", "--not-sealed")
    (place / "beside.txt").write_text("")
    run = pair.run(one)
    came = talk(pair.hers, one, "beside")
    plain = pair.plain(one, place)
    came = came and plain.until("PLAIN says")
    pair.hers.run("handoff", "message", one, "there is a second window")
    came = came and run.until("AGENT returns")
    page = pair.ann.words(f"/handoffs/{one}")
    pair.hers.run("handoff", "message", one, "the plain one may end")
    theirs, said = plain.end(), run.end()
    talked = pair.hers.run("handoff", "messages", one)
    check(
        "freely: with a plain agent in a second window neither goes on without a person",
        came and "Not sent yet" in plain.lines()
        and re.search(r"'beside the plain one': .*isolated.*\(exit 1\)", said) is not None
        and re.search(r"AGENT returns .*without a person.*\(exit 1\)", said) is not None
        and "says it runs isolated" not in page and "beside the plain one" not in talked,
        (said, theirs, page[:1500]),
    )  # fmt: skip
    check(
        "freely: and the older run does not get it back when the plain one ends",
        re.search(r"'after the plain one': .*\(exit 1\)", said) is not None
        and "after the plain one" not in talked,
        said,
    )
    print(run.lines())
    print(plain.lines())
