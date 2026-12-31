"""Runs 3, 6 (for code), 7 and 8: unfinished work in a real git project, handed from one
computer to another with the real `botrbac`, and brought back."""

import base64
import json
import os
import re
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

from tests.journeys.world import Computer, Person, World

Saw = Callable[[str], None]
HALF = "def add(a, b):\n    return a + b\n\n\ndef quokka_total(rows):\n    # zebra: sum them\n"
DONE = HALF + "    return sum(rows)\n"
CHECKS = (
    "from calc import add, quokka_total\nassert add(1, 2) == 3\nassert quokka_total([1, 2]) == 3\n"
)
TEST = "python3 test_calc.py"


def _log_in(*pairs: tuple[Computer, Person]) -> None:
    """At once: each login asks the website every few seconds whether it was approved."""
    with ThreadPoolExecutor() as pool:
        for done in [pool.submit(computer.log_in, person) for computer, person in pairs]:
            done.result()


def git(folder: Path, *args: str) -> str:
    who = ["-c", "user.name=Made Up", "-c", "user.email=made-up@example.com"]
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    done = subprocess.run(  # noqa: S603 - fixed arguments
        ["git", *who, *args], cwd=folder, env=env, check=True, capture_output=True, text=True,  # noqa: S607
    )  # fmt: skip
    return done.stdout.strip()


def project(folder: Path, origin: Path) -> Path:
    """This computer's copy of the project: a clone of the one place both push to."""
    if not origin.exists():
        first = origin.parent / "first"
        first.mkdir()
        git(first, "init", "-q", "-b", "main")
        (first / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (first / "readme.txt").write_text("Adds things.\n")
        (first / "test_calc.py").write_text("from calc import add\nassert add(1, 2) == 3\n")
        git(first, "add", "-A")
        git(first, "commit", "-q", "-m", "start")
        git(origin.parent, "clone", "-q", "--bare", str(first), str(origin))
    git(folder, "clone", "-q", str(origin), str(folder / "calc"))
    return folder / "calc"


def halfway(top: Path) -> None:
    """An agent stopped in the middle: a commit nobody has yet, changes, and a new file."""
    git(top, "switch", "-q", "-c", "totals")
    (top / "test_calc.py").write_text(CHECKS)
    git(top, "commit", "-q", "-am", "the test first")
    (top / "calc.py").write_text(HALF)
    (top / "wombat-plan.txt").write_text("marmalade is next\n")


def everything(top: Path) -> dict[str, tuple[int, bytes]]:
    """Every file with its mode, and all that git keeps."""
    return {
        str(p.relative_to(top)): (p.lstat().st_mode, p.read_bytes())
        for p in sorted(top.rglob("*"))
        if p.is_file() and not p.is_symlink()
    }


def id_of(said: str) -> str:
    found = re.search(r"^(?:Sent|Ready): (\S+)$", said, re.M)
    assert found, said
    return found[1]


def place_of(said: str) -> Path:
    found = re.search(r"^The work is in (.+)$", said, re.M)
    assert found, said
    return Path(found[1])


def test_run_3_out_of_tokens(w: World, saw: Saw, tmp_path: Path) -> None:
    ann = w.person("ann")
    laptop, desk = Computer(tmp_path, "laptop"), Computer(tmp_path, "desk")
    _log_in((laptop, ann), (desk, ann))
    origin = tmp_path / "origin.git"
    top, other = project(laptop.folder, origin), project(desk.folder, origin)
    halfway(top)
    # The agent's hook for its usage limit offers the command, and sends nothing by itself.
    stopped = {"hook_event_name": "StopFailure", "error": "rate_limit", "cwd": str(top),
               "error_details": "You have hit your session limit"}  # fmt: skip
    offer = laptop.run("check", "--agent", "claude-code", typed=json.dumps(stopped), cwd=top)
    assert "botrbac handoff create --to" in offer
    assert "No handoffs." in laptop.run("handoff", "list")
    before, theirs = everything(top), everything(other)

    create = ["handoff", "create", "--to", "desk", "--file", "wombat-plan.txt", "--note",
              "Finish the total", "--test", TEST, "--exit", "1"]  # fmt: skip
    assert "needs a person" in laptop.run(*create, cwd=top, code=1)  # an agent may not
    # To a computer of her own it is sealed: one question before it leaves.
    said = laptop.ask(*create, answers="y", cwd=top)
    assert "Sealed: only their computer can open it" in said and "Sent: " in said
    handoff = id_of(said)

    said = desk.ask("handoff", "accept", handoff, answers="y", cwd=other)
    place = place_of(said)
    assert "Finish the total" in said and "exit code 1" in said
    assert (place / "calc.py").read_text() == HALF
    assert (place / "wombat-plan.txt").read_text() == "marmalade is next\n"
    assert {k: v for k, v in everything(other).items() if not k.startswith(".git/")} == {
        k: v for k, v in theirs.items() if not k.startswith(".git/")
    }
    (place / "calc.py").write_text(DONE)
    (place / "wombat-plan.txt").write_text("done\n")
    ran = subprocess.run(["python3", "-B", "test_calc.py"], cwd=place, check=False)  # noqa: S607
    assert ran.returncode == 0
    desk.ask("handoff", "return", "--note", "It adds up now", "--changed", "calc.py",
             "--changed", "wombat-plan.txt", "--test", TEST, "--exit", "0",
             answers="y", cwd=place)  # fmt: skip

    assert everything(top) == before
    apply = ["handoff", "apply", handoff, "--run-tests"]
    assert "needs a person" in laptop.run(*apply, cwd=top, code=1)
    said = laptop.ask(*apply, answers="yn", cwd=top, code=1)
    assert "+    return sum(rows)" in said and "It adds up now" in said and "Not applied" in said
    assert "\nMatches\n" in said, said
    assert everything(top) == before
    saw("handed off halfway, finished under a second --home, came back: Matches, tests run again")
    said = laptop.ask(*apply, answers="yy", cwd=top)
    assert "Applied: 2 files" in said
    after = everything(top)
    assert {k for k in after if after[k] != before.get(k)} == {"calc.py", "wombat-plan.txt"}
    assert after.keys() == before.keys()
    assert (top / "calc.py").read_text() == DONE
    git(top, "diff", "--quiet", "HEAD", "--", "test_calc.py", "readme.txt")
    assert "Done" in ann.words(f"/handoffs/{handoff}")
    saw("the first folder, git included, was byte for byte the same until apply")


def _create(ann: Person, hers: Computer, top: Path, to: str, *how: str) -> str:
    """Her work as it is, written, and sent on the website after she read it through."""
    said = hers.ask("handoff", "create", "--to", to, "--file", "wombat-plan.txt",
                    "--note", "Tell nobody about the platypus", "--title", "Kangaroo release",
                    "--test", TEST, *how, answers="y", cwd=top)  # fmt: skip
    link = re.search(r"It waits for your OK: (\S+)", said)
    assert link, said
    page = urlparse(link[1]).path
    assert "Not sent yet" in ann.words(page)
    ann.press(page, f"{page}/send")
    return id_of(said)


def _to_ben(
    w: World, tmp_path: Path, *more: str
) -> tuple[Person, Person, Computer, Computer, Path, Path, str]:
    """Two people on two computers; Ann's unfinished work, sent and approved on the website."""
    ann, ben = w.person("ann"), w.person("ben")
    ann.pair(ben)
    hers, his = Computer(tmp_path, "ann-pc"), Computer(tmp_path, "ben-pc")
    _log_in((hers, ann), (his, ben))
    origin = tmp_path / "origin.git"
    top, other = project(hers.folder, origin), project(his.folder, origin)
    halfway(top)
    how = more or ("--sealed", "--to-computer", his.id)
    handoff = _create(ann, hers, top, ben.email, *how)
    return ann, ben, hers, his, top, other, handoff


def _take(his: Computer, other: Path, handoff: str) -> Path:
    return place_of(his.ask("handoff", "accept", handoff, answers="y", cwd=other))


def _finish(his: Computer, other: Path, handoff: str, files: dict[str, str], *claims: str) -> None:
    _give_back(his, _take(his, other, handoff), files, *claims)


def _give_back(his: Computer, place: Path, files: dict[str, str], *claims: str) -> None:
    for name, text in files.items():
        (place / name).write_text(text)
    said = [part for claim in claims for part in ("--changed", claim)]
    his.ask("handoff", "return", "--note", "An aardvark did it", *said, answers="y", cwd=place)


def test_run_6_a_lie_about_code(w: World, saw: Saw, tmp_path: Path) -> None:
    ann, ben, hers, his, top, other, handoff = _to_ben(w, tmp_path)
    three = {"calc.py": DONE, "wombat-plan.txt": "done\n", "readme.txt": "Now with ads.\n"}
    _finish(his, other, handoff, three, "calc.py", "wombat-plan.txt")
    _release(ben, handoff)
    said = hers.ask("handoff", "apply", handoff, "--run-tests", answers="yn", cwd=top, code=1)
    assert "\nDoesn't match\n  - readme.txt: changed, but they did not say so.\n" in said, said
    assert (top / "readme.txt").read_text() == "Adds things.\n"
    saw("for code: claimed 2, changed 3: Doesn't match, and it names readme.txt")


def _release(ben: Person, handoff: str) -> None:
    """In Ask me mode the result waits for his OK on the website as well."""
    page = f"/handoffs/{handoff}"
    ben.press(page, f"{page}/act", having={"action": "result_send"})


# Of the brief, the title, the files' names and contents, the branch, the test, the note back.
WORDS = ("platypus", "Kangaroo", "calc.py", "wombat", "quokka", "zebra", "marmalade", "totals",
         "readme", "python3 test", "aardvark", "sum(rows)")  # fmt: skip


def _encoded(word: str) -> set[str]:
    """How a word looks inside base64, wherever in it the word starts: new files travel so."""
    out = set()
    for before in range(3):
        coded = base64.b64encode(b"\0" * before + word.encode()).decode().rstrip("=")
        # Without the signs at either end that its neighbours have a part in.
        inner = coded[-(-before * 4 // 3) : -1]
        out |= {inner, inner.replace("+", "-").replace("/", "_")}
    return out


def _found_in(text: str) -> list[str]:
    low = text.lower()
    return [w for w in WORDS if w.lower() in low or any(code in text for code in _encoded(w))]


def test_the_search_sees_through_base64() -> None:
    for before in range(3):
        text = base64.b64encode(b"x" * before + b"marmalade is next").decode()
        assert _found_in(text) == ["marmalade"]


# Ben's agent was not started by `botrbac` in its sandbox, so it does not run isolated.
ANY = {"where": "any", "warned": "on"}


def _act(who: Person, handoff: str, action: str, **filled: str) -> None:
    page = f"/handoffs/{handoff}"
    who.press(page, f"{page}/act", having={"action": action}, **filled)


def test_run_7_sealed(w: World, saw: Saw, tmp_path: Path) -> None:
    ann, ben, hers, his, top, other, handoff = _to_ben(w, tmp_path)
    how = ("--sealed", "--to-computer", his.id)
    declined, stopped = (_create(ann, hers, top, ben.email, *how) for _ in range(2))
    his.ask("handoff", "decline", declined, answers="y")
    _take(his, other, stopped)
    hers.ask("handoff", "stop", stopped, answers="y")

    place = _take(his, other, handoff)
    for action in ("free", "ask"):  # messages go only while both let it run freely
        for who in (ann, ben):
            _act(who, handoff, action, **(ANY if action == "free" else {}))
        if action == "free":
            said = his.run("handoff", "message", handoff, "The quokka is asleep")
            assert "Sent." in said
            heard_it = hers.run("handoff", "messages", handoff)
            assert "They, message" in heard_it and "  > The quokka is asleep" in heard_it
    his.run("handoff", "message", handoff, "The quokka is awake", code=1)  # not free any more
    _give_back(his, place, {"calc.py": HALF + "    return 0\n"}, "calc.py")
    _act(ben, handoff, "result_send")
    hers.ask("handoff", "again", handoff, "--note", "The zebra rows are always nought", answers="y")
    _act(ann, handoff, "held_send")
    _give_back(his, place, {"calc.py": DONE, "readme.txt": "Now with ads.\n"}, "calc.py")
    _act(ben, handoff, "result_send")
    said = hers.ask("handoff", "apply", handoff, "--run-tests", answers="yy", cwd=top)
    assert "\nDoesn't match\n  - readme.txt: changed, but" in said and "Applied: 2 files" in said
    assert "aardvark" in said and (top / "calc.py").read_text() == DONE

    pages = ""
    for one, state in ((handoff, "Done"), (declined, "Declined"), (stopped, "Stopped")):
        for who in (ann, ben):
            shown = who.words(f"/handoffs/{one}")
            assert state in shown and "Sealed: only their computer can open it" in shown
            assert '"epk"' not in shown and '"ct"' not in shown  # nor is a box printed
            pages += shown
    everywhere = {
        "the store": w.order("dump"), "a request": w.order("heard"),
        "the log": w.log(), "a page": pages,
        "her Activity": ann.activity(), "his Activity": ben.activity(),
    }  # fmt: skip
    assert all(handoff in everywhere[name] for name in ("the store", "a request"))
    assert "came back with a result" in everywhere["her Activity"]
    assert everywhere["the log"]
    leaked = {name: found for name, text in everywhere.items() if (found := _found_in(text))}
    assert leaked == {}
    saw("sent, a message, back, sent back, back with a lie, applied, closed; one declined, one "
        "stopped: nothing of it in the store, any request, Activity or the log")  # fmt: skip


def test_run_7_sealed_another_key_stops_it(w: World, saw: Saw, tmp_path: Path) -> None:
    ann, ben, hers, his, top, other, handoff = _to_ben(w, tmp_path)
    _finish(his, other, handoff, {"calc.py": DONE}, "calc.py")
    _release(ben, handoff)
    heard = w.order("heard")
    # The server, or whoever holds it, now offers another key for Ben's computer.
    bens = his.id
    real = w.order("another_key", terminal=bens)
    create = ["handoff", "create", "--to", ben.email, "--file", "wombat-plan.txt"]
    sent = heard.count("/api/terminal/handoffs/part")
    for more in ([], ["--sealed"], ["--to-computer", bens]):
        said = hers.ask(*create, "--note", "x", *more, cwd=top, code=1)
        assert "has changed" in said and "Nothing was sent or opened" in said, said
        assert "Sent: " not in said and "Ready: " not in said
    # What Ben sent before opens with his key, kept here since the start: the new one is not used.
    said = hers.ask("handoff", "apply", handoff, answers="n", cwd=top, code=1)
    assert "return sum(rows)" in said and "Not applied" in said
    assert "person" in hers.run("handoff", "keys", "accept", bens, code=1)  # not by an agent
    now = w.order("heard")
    assert now.count("/api/terminal/handoffs/part") == sent and _found_in(now) == []
    assert len(re.findall(r"^\S+  draft ", hers.run("handoff", "list"), re.M)) == 0
    saw("another key for Ben’s computer: Ann’s sending stopped, nothing left")
    w.order("another_key", terminal=bens, key=real)
    assert "Ready: " in hers.ask(*create, "--note", "x", answers="y", cwd=top)


def test_run_7_sealed_the_search_finds_what_is_not_sealed(
    w: World, saw: Saw, tmp_path: Path
) -> None:
    _to_ben(w, tmp_path, "--not-sealed")
    assert {"platypus", "Kangaroo", "calc.py", "quokka", "marmalade"} <= set(
        _found_in(w.order("heard"))
    )
    saw("the same search finds an unsealed one, so it would have found this")


KEY = "\n".join(
    [
        "-----BEGIN " + "PRIVATE KEY-----",
        "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7",
        "-----END " + "PRIVATE KEY-----",
        "",
    ]
)
TOKEN = "ghp_" + "".join(f"{n % 10}{chr(97 + n)}{chr(65 + n)}" for n in range(12))


@pytest.mark.parametrize("sealed", [True, False])
def test_run_8_secrets(w: World, saw: Saw, tmp_path: Path, sealed: bool) -> None:
    ann = w.person("ann")
    laptop, desk = Computer(tmp_path, "laptop"), Computer(tmp_path, "desk")
    _log_in((laptop, ann), (desk, ann))
    top = project(laptop.folder, tmp_path / "origin.git")
    halfway(top)
    create = ["handoff", "create", "--to", "desk", "--note", "Finish it",
              "--sealed" if sealed else "--not-sealed"]  # fmt: skip
    (top / ".env").write_text("COLOUR=vermilion\n")
    (top / "deploy.txt").write_text(KEY)
    clean = (top / "calc.py").read_text()
    seen: list[str] = []

    def blocked(name: str, why: str, *more: str) -> None:
        said = laptop.ask(*create, *more, cwd=top, code=1)
        assert name in said and why in said, said
        assert "Sent: " not in said and "[y/N]" not in said  # refused before it asks anything
        seen.append(name)

    blocked(".env", "secrets", "--file", ".env")
    git(top, "add", "-f", ".env")
    blocked(".env", "secrets")
    git(top, "rm", "-q", "-f", ".env")
    blocked("deploy.txt", "private key", "--file", "deploy.txt")
    (top / "calc.py").write_text(f'{clean}    token = "{TOKEN}"\n')
    blocked("calc.py", "looks like a key or token")
    git(top, "add", "calc.py")
    blocked("calc.py", "looks like a key or token")

    heard: Any = w.order("heard")
    for action in ("create", "part"):
        assert f"/api/terminal/handoffs/{action}" not in heard
    for secret in ("vermilion", "MIIEvQIBADANBg", TOKEN):
        assert secret not in heard and secret not in w.order("dump")
    (top / "calc.py").write_text(clean)
    assert "Sent: " in laptop.ask(*create, answers="y", cwd=top)  # the same work without them
    saw(f"{len(seen)} tries with .env, a private key and a token: nothing reached the server")
