"""An agent in the sandbox sends its work back by itself (handoffs/giveback.py), and what it
could try. `vm run` is played by a function that has the shared folder and the work;
tests/sandbox/freely.py does it with the real image."""

import json
import os
import re
import secrets
import socket
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from botrbac_cli import main as cli
from botrbac_cli.handoffs import giveback, isolated, launcher, verify
from botrbac_cli.handoffs.carry import Stopped
from botrbac_cli.sandbox import ready
from tests.conftest import OWNER_EMAIL
from tests.test_handoff_bundle import TOKEN, other, project  # noqa: F401 (fixtures)
from tests.test_handoff_commands import (  # noqa: F401 (fixtures)
    EVE,
    FINISHED,
    desks,
    handed_over,
    nothing_left,
)
from tests.test_handoff_keys import laptop, site  # noqa: F401 (fixtures)

OUTSIDE = "words that are not in the folder"


class Inside:
    """The agent's side of one run: its folder, and its way out."""

    def __init__(self, web, handoff_id: str, talk: Path, work: Path) -> None:
        self.web, self.id, self.talk, self.work = web, handoff_id, talk, work

    def ask(self, **asked) -> dict:
        """What an agent can write there by itself, whatever the command line would say."""
        name = secrets.token_hex(16)
        launcher._write(self.talk, f"{name}.ask", asked)
        end = time.monotonic() + 30
        while not (self.talk / f"{name}.answer").exists():
            assert time.monotonic() < end
            time.sleep(0.02)
        return launcher._read(self.talk / f"{name}.answer")

    def back(self, **more) -> str:
        """Ask for a return, with what it says it changed."""
        answer = self.ask(**{"do": "return", "note": "Done", "changed": ["src/add.py"], **more})
        return ("ok: " if answer["ok"] else "no: ") + "\n".join(answer["lines"])

    @property
    def state(self) -> str:
        return str(self.web.record(self.id)["state"])

    @property
    def came(self) -> str:
        """All that reached the website of what goes back."""
        kept = self.web.record(self.id)["pieces"]
        return "".join(
            self.web.book.get_part(self.id, int(p.split(".")[0]), "back", int(p.split(".")[2]))
            for p in kept
            if ".back." in p
        )


@pytest.fixture
def run(desks, monkeypatch) -> Callable[..., str]:  # noqa: F811
    """run(agent) hands work over, and calls `agent` as the program in Eve's sandbox. What
    `accept` printed."""
    web, ann, eve = desks
    monkeypatch.setattr(verify, "sandbox_ready", lambda: True)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k" * 40)
    monkeypatch.setattr(launcher, "EVERY", 0.02)
    monkeypatch.setattr(isolated, "LAST_TRIES", (0,))
    numbers = {"reads": "1", "changes": "1", "hours": "72", "open": "5"}

    def go(agent, free: bool = True, why: str = "", how=("--not-sealed",)) -> str:
        monkeypatch.setattr(ready, "confirm", lambda *a, **k: why)
        if free:  # Eve's half as the form stands: isolated
            path = f"/handoffs/with/{web.link}"
            web._post(EVE, path, free="on", where="isolated", **numbers)
        handoff_id = handed_over(ann, "--to", EVE, *how)
        broke: list[BaseException] = []

        def sandbox(argv: list[str]) -> int:
            folder = Path(argv[argv.index("--folder") + 1])
            inside = Inside(web, handoff_id, Path(argv[argv.index("--talk") + 1]), folder)
            wanted = "not isolated" if why else "isolated"
            end = time.monotonic() + 10
            while web.record(handoff_id)["where"] != wanted and time.monotonic() < end:
                time.sleep(0.02)
            (folder / "src" / "add.py").write_text(FINISHED)
            try:
                agent(inside)
            except BaseException as exc:
                broke.append(exc)
                raise
            return 0

        real = cli.main
        monkeypatch.setattr(
            cli, "main", lambda argv: sandbox(argv) if argv[0] == "vm" else real(argv)
        )
        code, said = eve("accept", handoff_id, "--", "claude")
        monkeypatch.setattr(cli, "main", real)
        assert not broke and code == 0, said
        return said

    return go


def test_it_goes_back_and_forth_with_no_tap(run) -> None:
    def agent(me: Inside) -> None:
        assert me.back(test="pytest -q", exit=0) == "ok: Sent back."
        result = me.web.record(me.id)["result"]
        assert me.state == "returned" and result["sent"] and result["changed"] == ["src/add.py"]
        me.web._post(
            OWNER_EMAIL, f"/handoffs/{me.id}/act", action="again", turn="1", note="Add mul"
        )
        said = me.ask(do="messages", id=me.id)
        assert "> Add mul" in "\n".join(said["lines"]) and "sent it back" in str(said["lines"])
        (me.work / "src" / "add.py").write_text(FINISHED + "\n\ndef mul(a, b):\n    return a * b\n")
        assert me.back() == "ok: Sent back."
        assert me.web.record(me.id)["turn"] == 2 and me.state == "returned"

    assert "Nothing was sent" not in run(agent)


def test_the_command_in_the_sandbox(run, monkeypatch, capsys) -> None:
    def agent(me: Inside) -> None:
        monkeypatch.setenv(launcher.VARIABLE, str(me.talk))
        good = ["handoff", "return", "--note", "Done", "--changed", "src/add.py"]
        for more in (["--yes"], ["--allow-file", "a"], ["--allow-secret=a"], ["--leave-out", "a"],
                     ["--output", "a"], [me.id], ["ho_other"]):  # fmt: skip
            assert cli_main([*good, *more]) == 1 and me.state == "accepted", more
        for more in (["--allow-sec", "a"], ["--leave", "a"], ["--YES"]):
            with pytest.raises(SystemExit):
                cli_main([*good, *more])
        assert me.came == ""
        assert cli_main(good[:4]) == 1  # which files?
        assert cli_main(good) == 0 and me.state == "returned"
        monkeypatch.delenv(launcher.VARIABLE)

    cli_main = cli.main
    said = run(agent)
    assert "Say which files you changed" in said and "takes no --leave-out" in said


def test_only_what_an_agent_may_say_is_read(run) -> None:
    def agent(me: Inside) -> None:
        for name in ("id", "yes", "allow_file", "allow-file", "allow_secret", "--allow-secret",
                     "leave_out", "leave-out", "output", "run", "turn", "place"):  # fmt: skip
            assert me.back(**{name: ["src/add.py"]}).startswith("no: In this sandbox return"), name
        for wrong in ({"note": 5}, {"changed": "src/add.py"}, {"changed": [5]}, {"exit": "0"},
                      {"test": ["x"]}, {"exit": True, "test": "x"}, {"exit": 1}):  # fmt: skip
            assert me.back(**wrong).startswith("no: "), wrong
        assert me.back(changed=[]).startswith("no: Say which files")
        assert me.back(note="x" * 60_000 + "\u200b" * 700).startswith(("no: ", "ok: "))

    run(agent)


def test_a_match_stops_it_and_the_person_here_is_told(run) -> None:
    def agent(me: Inside) -> None:
        for name, text in {
            ".env": "A=1\n", ".claude/settings.json": "{}", ".github/workflows/x.yml": "on: push\n",
            "src/key.py": f"key = '{TOKEN}'\n",
        }.items():  # fmt: skip
            file = me.work / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text)
            said = me.back()
            assert said.startswith("no: ") and name in said and giveback.HERE in said, said
            assert TOKEN not in said and "--allow-secret" not in said
            file.unlink()
        for more in ({"note": f"use {TOKEN}"}, {"test": f"K={TOKEN} x"}, {"changed": [TOKEN]}):
            assert "looks like a key or token" in me.back(**more), more
        (me.work / ".env").write_text("A=1\n")
        me.back()
        assert me.came == "" and me.state == "accepted"

    said = run(agent)
    assert "The agent asked to send the work back. Nothing was sent:" in said and ".env" in said


def test_a_file_let_through_when_it_came_is_looked_at_again(run) -> None:
    def agent(me: Inside) -> None:
        kept = giveback.carry.record(me.id)
        giveback.carry.keep(me.id, allow_secret=[*kept["allow_secret"], ".env"])
        (me.work / ".env").write_text("A=2\n")
        assert ".env" in me.back() and me.came == ""

    run(agent)


def test_links_and_special_files_never_bring_in_what_is_outside(run, tmp_path) -> None:
    far = tmp_path / "far"
    far.mkdir()
    (far / "add.py").write_text(OUTSIDE)
    (far / "new.py").write_text(OUTSIDE)

    def agent(me: Inside) -> None:
        for target in (far / "add.py", far, Path("../../far/add.py"), Path("/none")):
            (me.work / "way").symlink_to(target)
            assert me.back().startswith("no: ")
            (me.work / "way").unlink()
        os.mkfifo(me.work / "pipe")
        assert me.back().startswith(("no: ", "ok: "))
        (me.work / "pipe").unlink()
        assert OUTSIDE not in me.came
        if me.state == "returned":
            return
        with socket.socket(socket.AF_UNIX) as one:
            here = os.getcwd()
            os.chdir(me.work)
            one.bind("sock")
            os.chdir(here)
        me.back()
        assert OUTSIDE not in me.came

    run(agent)


def test_an_ignore_file_that_never_ends(run, monkeypatch) -> None:
    monkeypatch.setattr(giveback, "GIT_TIME", 2)

    def agent(me: Inside) -> None:
        (me.work / "src" / ".gitignore").unlink(missing_ok=True)
        os.mkfifo(me.work / "src" / ".gitignore")
        (me.work / "src" / "new.py").write_text("a = 1\n")
        assert me.back().startswith("no: ") and me.came == ""
        (me.work / "src" / ".gitignore").unlink()
        assert me.back() == "ok: Sent back."

    run(agent)


def test_a_folder_that_became_a_link_is_not_followed(run, tmp_path) -> None:
    far = tmp_path / "far"
    far.mkdir()
    for name in ("add.py", "new.py"):
        (far / name).write_text(OUTSIDE)

    def agent(me: Inside) -> None:
        (me.work / "src").rename(me.work / "was")
        (me.work / "src").symlink_to(far)
        assert me.back().startswith("no: ") and me.came == ""

    run(agent)


def test_nothing_from_outside_while_the_folder_is_swapped_all_the_time(tmp_path) -> None:
    """A folder on the way that is a link one moment and a folder the next."""
    top, far, over = tmp_path / "top", tmp_path / "far", threading.Event()
    (top / "sub").mkdir(parents=True)
    far.mkdir()
    (top / "sub" / "a.txt").write_text("mine")
    (far / "a.txt").write_text(OUTSIDE)
    os.symlink(far, top / "link")

    def swap() -> None:
        while not over.is_set():
            for one, two in (("sub", "was"), ("link", "sub"), ("sub", "link"), ("was", "sub")):
                os.rename(top / one, top / two)

    thread = threading.Thread(target=swap)
    thread.start()
    seen = set()
    try:
        for n in range(1500):
            copy = tmp_path / f"copy-{n}"
            try:
                giveback.copy_files(top, copy, ["sub", "sub/a.txt"])
            except Stopped:
                seen.add("stopped")
            if (copy / "sub" / "a.txt").exists() and not (copy / "sub").is_symlink():
                seen.add((copy / "sub" / "a.txt").read_text())
    finally:
        over.set()
        thread.join()
    assert "mine" in seen and OUTSIDE not in seen
    assert (far / "a.txt").read_text() == OUTSIDE and len(list(far.iterdir())) == 1


def test_what_is_checked_is_what_is_sent(run, monkeypatch) -> None:
    """The agent goes on writing while it is packed."""
    real = giveback.pack

    def slow(scratch, sent, folder, **more):
        monkeypatch.setattr(giveback, "pack", real)
        place["work"].joinpath("src", "add.py").write_text(f"key = '{TOKEN}'\n")
        place["work"].joinpath(".env").write_text("A=1\n")
        return real(scratch, sent, folder, **more)

    place: dict[str, Path] = {}

    def agent(me: Inside) -> None:
        place["work"] = me.work
        monkeypatch.setattr(giveback, "pack", slow)
        assert me.back() == "ok: Sent back."
        assert TOKEN not in me.came and ".env" not in me.came and me.came

    run(agent)


def test_larger_than_can_be_copied(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(giveback, "MAX_COPY", 10)
    (tmp_path / "top").mkdir()
    for name in "ab":
        (tmp_path / "top" / name).write_text("123456")
    with pytest.raises(Stopped, match="larger than"):
        giveback.copy_files(tmp_path / "top", tmp_path / "copy", ["a", "b"])


@pytest.mark.parametrize("free, why", [(False, ""), (True, "it is privileged")])
def test_without_run_freely_or_the_label_nothing_leaves(run, free, why) -> None:
    def agent(me: Inside) -> None:
        said = me.back()
        assert said.startswith("no: ") and "without a person" in said and giveback.HERE in said
        assert me.came == "" and me.state == "accepted"

    assert "The agent asked to send the work back" in run(agent, free=free, why=why)


def test_the_label_lost_on_the_way_makes_it_wait_for_a_person(run, monkeypatch) -> None:
    def agent(me: Inside) -> None:
        real = giveback.give

        def late(*args, **more):
            record = me.web.book.book
            record.change(me.id, lambda found: found.update(where="not isolated"))
            return real(*args, **more)

        monkeypatch.setattr(giveback, "give", late)
        monkeypatch.setattr(isolated, "say", lambda *a, **k: True)
        assert "It waits for a person's OK: http" in me.back()
        assert me.state == "working" and not me.web.record(me.id)["result"]["sent"]

    run(agent)


def test_after_stop_nothing_goes(run) -> None:
    def agent(me: Inside) -> None:
        me.web._post(OWNER_EMAIL, f"/handoffs/{me.id}/act", action="stop")
        assert "is cancelled. Nothing was sent" in me.back()
        assert not me.ask(do="message", id=me.id, kind="question", text="hello")["ok"]
        assert me.state == "cancelled" and me.came == ""

    run(agent)


def test_two_returns_at_once_are_one(run) -> None:
    def agent(me: Inside) -> None:
        said: list[str] = []
        both = [threading.Thread(target=lambda: said.append(me.back())) for _ in range(2)]
        for one in both:
            one.start()
        for one in both:
            one.join()
        assert sorted(s[:3] for s in said) == ["no:", "ok:"] and me.state == "returned"
        rows = [m for m in me.ask(do="messages", id=me.id)["lines"] if "returned the work" in m]
        assert len(rows) == 1

    run(agent)


def test_an_agent_beside_the_sandbox_gets_nothing_of_it(run, desks) -> None:  # noqa: F811
    """Another agent on the same computer, while the isolated run goes on."""
    _web, _ann, eve = desks

    def agent(me: Inside) -> None:
        code, said = eve("message", me.id, "from beside it", say=None)
        assert code == 1 and "only while you run isolated" in said
        code, said = eve("return", me.id, "--changed", "src/add.py", say=None)
        assert code == 1 and "needs a person" in said and me.came == ""
        assert me.ask(do="message", id=me.id, kind="message", text="from inside")["ok"]
        assert me.back() == "ok: Sent back."

    run(agent)


def test_a_result_that_went_is_not_said_to_wait(run, desks) -> None:  # noqa: F811
    """An older question that still waits for a person has the same link."""
    _web, _ann, eve = desks

    def agent(me: Inside) -> None:
        assert "waits for a person" in eve("message", me.id, "Which?", "--kind", "question")[1]
        assert me.back() == "ok: Sent back."

    run(agent)


def test_the_brief_says_how(desks, run) -> None:  # noqa: F811
    seen: list[str] = []

    def agent(me: Inside) -> None:
        kept = giveback.carry.record(me.id)
        sent = giveback.bundle.load(kept["sent"])
        for inside in (True, False):
            seen.append(giveback.brief.for_agent(sent, "x", me.id, inside=inside))
        assert json.dumps(kept)

    run(agent)
    assert "botrbac handoff return --note TEXT --changed FILE" in seen[0]
    assert re.search(r"botrbac handoff return \S+ --note TEXT", seen[1])
