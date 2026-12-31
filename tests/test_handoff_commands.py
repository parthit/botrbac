"""`botrbac handoff create`, `accept`, `return` and `apply`: two computers with their own botrbac
folder, two copies of a real git project, and everything that has to stop them."""

import io
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from botrbac_cli import check, hooks, policy, protect, session, state
from botrbac_cli import main as cli
from botrbac_cli.handoffs import brief, bundle, carry, known, offer, start, verify
from botrbac_cli.main import main
from tests import dash
from tests.conftest import BASE_URL, OWNER_EMAIL
from tests.terminal_helpers import cache_policy
from tests.test_external_sharing import _pair
from tests.test_handoff_bundle import (  # noqa: F401 - project and other are fixtures
    TOKEN,
    half_finished,
    other,
    project,
    run,
    snapshot,
)
from tests.test_handoff_keys import EVE, laptop, site  # noqa: F401 - fixtures

FINISHED = "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n"


@pytest.fixture(autouse=True)
def nothing_left(tmp_path, monkeypatch):
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "tmp"))
    monkeypatch.setenv("HOME", str(tmp_path / "person"))
    monkeypatch.delenv("BOTRBAC_SESSION", raising=False)
    yield
    assert list((tmp_path / "tmp").iterdir()) == []


class Desk:
    """One person at one computer, in their copy of the project."""

    def __init__(self, computer, folder: Path, monkeypatch, capsys):
        self.computer, self.folder, self.patch, self.capsys = computer, folder, monkeypatch, capsys
        self.id = computer.id

    def __call__(self, *args: str, say: str | None = "y", at: Path | None = None) -> tuple:
        """(exit code, everything printed). `say`: what is typed at each question; None: no
        person is there."""
        self.computer.use()
        self.patch.chdir(at or self.folder)
        self.patch.setattr("builtins.input", lambda question="": say or "")
        self.patch.setattr(cli, "_interactive", lambda: say is not None)
        self.capsys.readouterr()
        code = main(["handoff", *args])
        return code, "".join(self.capsys.readouterr())


class Website:
    """The real app: what it keeps, its pages for the two people, and the line to it."""

    def __init__(self, app, people):
        self.app, self.people = app, people
        self.book = self.app.state.handoffs
        self.link = _pair(self.app, OWNER_EMAIL, EVE)
        # Set by a test to change what goes by, as a hostile website or a bad line would.
        self.between = lambda action, body, answer: answer

    @property
    def rows(self) -> list[dict]:
        """Every handoff Ann wrote, the oldest first."""
        return self.book.book.of(OWNER_EMAIL)[::-1]

    def record(self, handoff_id: str) -> dict:
        return next(row for row in self.rows if row["id"] == handoff_id)

    def pieces(self, handoff_id: str) -> list[str]:
        return [self.book.get_part(handoff_id, int(turn), direction, int(seq))
                for turn, direction, seq in
                (place.split(".") for place in self.record(handoff_id)["pieces"])]  # fmt: skip

    def _post(self, email: str, path: str, **form: str) -> None:
        r = dash.post(self.people[email], path, **form)
        assert r.status_code == 303, r.text

    def pairing(self, email: str, **form: str) -> None:
        """This person's page about the other one: free, send, out, accept."""
        numbers = {"reads": "1", "changes": "1", "hours": "72", "open": "5"}
        self._post(email, f"/handoffs/with/{self.link}", **numbers, **form)

    def ok(self, email: str, handoff_id: str) -> None:
        """The person opens the link that the command printed, and says yes there."""
        path = f"/handoffs/{handoff_id}"
        page = self.people[email].get(path).text
        if digest := re.search(r'name="digest" value="([^"]+)"', page):
            self._post(email, f"{path}/send", digest=digest[1])
        elif 'value="result_send"' in page:
            self._post(email, f"{path}/act", action="result_send")
        else:
            held = re.search(
                r'value="held_send">\s*<input type="hidden" name="id" value="(\w+)"', page
            )
            assert held, page
            self._post(email, f"{path}/act", action="held_send", id=held[1])

    def altered(self, request, response) -> httpx.Response:
        action = request.url.path.removeprefix("/api/terminal/handoffs/")
        if response.status_code != 200 or action in (request.url.path, "key", "keys"):
            return response
        return httpx.Response(
            200, json=self.between(action, json.loads(request.content), response.json())
        )


@pytest.fixture
def desks(site, laptop, project, other, monkeypatch, capsys):  # noqa: F811
    """(the website, Ann's desk, Eve's desk): two people who are paired. Ann turned on Send
    without asking for Eve; what Eve sends back waits for her."""
    web, made = Website(*site), []
    web.pairing(OWNER_EMAIL, free="on", send="on")
    for email, name, folder in ((OWNER_EMAIL, "ann-pc", project), (EVE, "eve-pc", other)):
        computer = laptop(email, name)
        computer.own()
        send = computer.client.send

        def routed(request, send=send, **kwargs):
            return web.altered(request, send(request, **kwargs))

        computer.client.send = routed
        made.append(Desk(computer, folder, monkeypatch, capsys))
    half_finished(project)
    return web, *made


def handed_over(ann, *args: str) -> str:
    code, said = ann("create", "--file", "notes.txt", "--note", "Please finish sub", *args)
    assert code == 0, said
    return said.split("Sent: ")[1].split()[0]


def worked_on(eve, handoff_id: str, *args: str) -> Path:
    code, said = eve("accept", handoff_id, *args)
    assert code == 0, said
    place = Path(said.split("The work is in ")[1].splitlines()[0])
    (place / "src" / "add.py").write_text(FINISHED)
    return place


def sent_back(web, eve, handoff_id: str, *args: str) -> None:
    code, said = eve("return", handoff_id, *args)
    assert code == 0 and f"It waits for your OK: {BASE_URL}/handoffs/{handoff_id}" in said, said
    web.ok(EVE, handoff_id)


# ---- there and back ----------------------------------------------------------------------------


@pytest.mark.parametrize("sealed", [True, False])
def test_the_whole_way(desks, project, other, sealed):  # noqa: F811
    web, ann, eve = desks
    before, theirs = snapshot(project), snapshot(other)
    to = ["--to", EVE, "--to-computer", eve.id] if sealed else ["--to", EVE, "--not-sealed"]
    code, said = ann("create", "--file", "notes.txt", "--test", "pytest -q", "--exit", "1", *to)
    labels = [carry.SEALED, carry.ENCRYPTED]
    label, not_label = labels if sealed else labels[::-1]
    base = run(project, "rev-parse", "HEAD")
    assert code == 0 and label in said and not_label not in said
    for shown in ("Branch: main", base, "changed  src/add.py  +4 -1", "removed  src/old.py",
                  "added    notes.txt", "Tests: pytest -q, exit code 1", "KB"):  # fmt: skip
        assert shown in said, shown
    assert ("You have not compared the words" in said) is sealed
    (row,) = web.rows
    handoff_id = row["id"]
    assert ("src/add.py" in json.dumps(row) + "".join(web.pieces(handoff_id))) is not sealed

    code, said = eve("accept", handoff_id)
    assert code == 0 and label in said and "Tests: pytest -q" in said
    assert web.record(handoff_id)["state"] == "accepted" and row["bundle"]["check"] in said
    place = other.parent / f"project-handoff-{handoff_id[:16]}"
    assert run(place, "branch", "--show-current") == f"handoff/{handoff_id}"
    now = {k: v for k, v in snapshot(other).items() if not k.startswith(".git/")}
    assert now == {k: v for k, v in theirs.items() if not k.startswith(".git/")}
    (place / "src" / "add.py").write_text(FINISHED)
    code, said = eve("return", "--note", "sub is done", "--changed", "src/add.py", "--test",
                     "pytest -q", "--exit", "0", at=place / "src")  # fmt: skip
    assert code == 0 and "changed  src/add.py  +1" in said and label in said
    assert "Sent back" not in said and "Nothing came back yet" in ann("apply", handoff_id)[1]
    web.ok(EVE, handoff_id)

    assert snapshot(project) == before  # nothing here changed until apply
    code, said = ann("apply", handoff_id, say="n")
    assert code == 1 and "+    return a - b" in said and "sub is done" in said
    assert snapshot(project) == before
    code, said = ann("apply", handoff_id)
    assert code == 0 and "Applied: 1 file." in said, said
    after = snapshot(project)
    assert [k for k in after if after[k] != before.get(k)] == ["src/add.py"]
    assert before.keys() == after.keys()
    assert (project / "src" / "add.py").read_text() == FINISHED
    row = web.record(handoff_id)  # their claim holds; the tests were not run here
    assert row["state"] == "closed" and row["proof"]["return"]["answer"] == "unknown"
    assert "applied already" in ann("apply", handoff_id)[1]


def test_a_claim_that_is_not_so_is_said(desks):
    web, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    worked_on(eve, handoff_id)
    sent_back(web, eve, handoff_id, "--changed", "run.sh")
    code, said = ann("apply", handoff_id, say="n")
    assert "Doesn't match" in said and "run.sh" in said


@pytest.mark.parametrize("said", [[], ["--changed", "src/add.py"]])
def test_no_claim_is_not_a_claim_that_nothing_changed(desks, said):
    web, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--not-sealed")
    worked_on(eve, handoff_id)
    sent_back(web, eve, handoff_id, *said)
    assert web.record(handoff_id)["result"]["changed"] == (["src/add.py"] if said else None)
    code, shown = ann("apply", handoff_id, say="n")
    assert ("did not say which files" in shown) is not bool(said)


def test_sent_back_for_more(desks, project):  # noqa: F811
    web, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    place = worked_on(eve, handoff_id)
    sent_back(web, eve, handoff_id)
    code, said = ann("again", handoff_id, "--note", "Add mul")
    assert code == 0 and "not sealed" in said and "It waits for your OK" in said
    assert "Sent back" not in said and "Add mul" not in eve("show", handoff_id)[1]
    web.ok(OWNER_EMAIL, handoff_id)
    assert "Add mul" in eve("show", handoff_id)[1]
    (place / "src" / "add.py").write_text(FINISHED + "\n\ndef mul(a, b):\n    return a * b\n")
    sent_back(web, eve, handoff_id)
    assert ann("apply", handoff_id)[0] == 0
    assert "def mul" in (project / "src" / "add.py").read_text()


def test_without_a_person_nothing_leaves_or_comes_in(desks, project, other):  # noqa: F811
    web, ann, eve = desks
    code, said = ann("create", "--to", EVE, "--to-computer", eve.id, say=None)
    assert code == 1 and "needs a person" in said and web.rows == []
    assert ann("create", "--to", EVE, "--to-computer", eve.id, say="n")[0] == 1
    assert_only_an_empty_draft(web, 0)
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    before = snapshot(other)
    for say in (None, "n"):
        assert eve("accept", handoff_id, say=say)[0] == 1
        assert web.record(handoff_id)["state"] == "offered" and snapshot(other) == before
    worked_on(eve, handoff_id)
    assert eve("return", handoff_id, say=None)[0] == 1
    web.pairing(EVE, free="on")  # both run freely now: what is accepted from here on
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    worked_on(eve, handoff_id)
    code, said = eve("return", handoff_id, say=None)
    assert code == 0 and "Sent back." in said
    before = snapshot(project)
    assert ann("apply", handoff_id, say=None)[0] == 1 and snapshot(project) == before


def test_an_agent_accepts_the_persons_own_and_what_they_let_in(desks):
    web, ann, eve = desks
    web.pairing(EVE, free="on", accept=eve.id)
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    assert eve("accept", handoff_id, say=None)[0] == 0
    assert carry.agent_may_accept(handoff_id) and not carry.agent_may_accept("ho_other")


def test_to_another_computer_of_your_own(laptop, desks):  # noqa: F811
    web, ann, _eve = desks
    second = laptop(OWNER_EMAIL, "desk")
    second.own()
    code, said = ann("create", "--to", "desk")
    assert code == 0 and carry.SEALED in said
    (row,) = web.rows
    assert row["to"]["terminal"] == second.id and row["state"] == "offered"


def test_stop_and_decline(desks, other):  # noqa: F811
    web, ann, eve = desks
    one, two = (
        handed_over(ann, "--to", EVE, "--to-computer", eve.id),
        handed_over(ann, "--to", EVE, "--to-computer", eve.id),
    )
    assert eve("decline", one, say="n")[0] == 1 and web.record(one)["state"] == "offered"
    assert eve("decline", one)[0] == 0 and web.record(one)["state"] == "declined"
    place = worked_on(eve, two)
    code, said = eve("stop", two)
    assert code == 0 and str(place) in said and place.is_dir()
    assert ann("apply", two)[0] == 1 and "cancelled" in ann("list")[1]


# ---- who it is sealed to -----------------------------------------------------------------------


def test_a_known_computer_is_sealed_to_and_never_quietly_not(desks, site):  # noqa: F811
    web, ann, eve = desks
    code, said = ann("create", "--to", EVE)  # nobody met yet: said plainly
    assert code == 0 and carry.ENCRYPTED in said
    assert ann("create", "--to", EVE, "--sealed")[0] == 1
    handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    code, said = ann("create", "--to", EVE)
    assert code == 0 and carry.SEALED in said
    count = len(web.rows)
    site[0].state.terminal.sealing_keys.may_read = lambda caller, asked: caller.id == asked.id
    code, said = ann("create", "--to", EVE)
    assert code == 1 and "no key" in said and carry.ENCRYPTED not in said
    assert_only_an_empty_draft(web, count)


def assert_only_an_empty_draft(web, count: int) -> None:
    """One more than `count`: it was stopped, and never held a word or a piece of the work."""
    assert len(web.rows) == count + 1
    row = web.rows[-1]
    assert (row["state"], row["pieces"], row["title"], row["brief"]) == ("cancelled", {}, "", "")
    assert not {"files", "base", "patch_sha256"} & set(row["bundle"])


def test_the_words_are_shown_before_the_question(desks):
    web, ann, eve = desks
    code, said = ann("create", "--to", EVE, "--to-computer", eve.id, say="n")
    assert code == 1 and "You have not compared the words" in said and "Not sent." in said
    assert_only_an_empty_draft(web, 0)


def test_a_bare_id_is_enough_once_that_computer_was_met(desks):
    web, ann, eve = desks
    code, said = ann("create", "--to", eve.id)
    assert code == 1 and f"--to ADDRESS --to-computer {eve.id}" in said and web.rows == []
    handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    handoff_id = handed_over(ann, "--to", eve.id)
    assert web.record(handoff_id)["to"]["email"] == EVE and web.record(handoff_id)["sealed"]


def test_what_goes_to_another_person_waits_for_the_ok_on_the_website(desks):
    web, ann, eve = desks
    web.pairing(OWNER_EMAIL)
    code, said = ann("create", "--to", EVE, "--to-computer", eve.id)
    (row,) = web.rows
    handoff_id = row["id"]
    link = f"It waits for your OK: {BASE_URL}/handoffs/{handoff_id}"
    assert code == 0 and link in said and "Sent" not in said and row["state"] == "draft"
    assert "No handoffs." in eve("list")[1] and eve("accept", handoff_id)[0] == 1
    assert EVE in said and "You have not compared the words" in said
    assert link in ann("show", handoff_id)[1]
    web.ok(OWNER_EMAIL, handoff_id)
    assert link not in ann("show", handoff_id)[1]
    worked_on(eve, handoff_id)


def test_the_end_is_shown_as_a_time(desks):
    web, ann, _eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--not-sealed", "--until", "2h")
    end = datetime.fromtimestamp(web.record(handoff_id)["ends_at"]).astimezone()
    assert f"Ends: {end.strftime('%Y-%m-%d %H:%M')}\n" in ann("show", handoff_id)[1]


def test_a_changed_key_stops_both_ways(desks, project):  # noqa: F811
    web, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    worked_on(eve, handoff_id)
    sent_back(web, eve, handoff_id)
    ann.computer.use()
    kept = state.read_json(known.KEYS_FILE)
    (name,) = kept
    kept[name]["seal_key"] = ann.computer.own().computer.seal_key
    state.write_json(known.KEYS_FILE, kept)
    before = snapshot(project)
    for args in (["apply", handoff_id], ["create", "--to", EVE, "--to-computer", eve.id]):
        code, said = ann(*args)
        assert code == 1 and "has changed" in said and "Words before" in said
    assert snapshot(project) == before
    assert_only_an_empty_draft(web, 1)


def test_the_website_cannot_take_the_seal_off(desks, project):  # noqa: F811
    web, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    worked_on(eve, handoff_id)
    honest = web.between

    def lies(action, body, answer):
        return {**answer, "protection": carry.ENCRYPTED} if action == "show" else answer

    web.between = lies
    code, said = eve("return", handoff_id)
    assert code == 1 and "came sealed" in said
    web.between = honest
    sent_back(web, eve, handoff_id)
    web.between = lies
    before = snapshot(project)
    code, said = ann("apply", handoff_id)
    assert code == 1 and "You sealed it" in said and snapshot(project) == before


def test_a_box_that_was_changed_or_swapped_is_not_opened(desks, other):  # noqa: F811
    web, ann, eve = desks
    one, two = (
        handed_over(ann, "--to", EVE, "--to-computer", eve.id),
        handed_over(ann, "--to", EVE, "--to-computer", eve.id),
    )
    before = snapshot(other)
    honest, (good,), (others,) = web.between, web.pieces(one), web.pieces(two)
    for bad in (good[:-8] + "AAAAAAA=", others, "{}", ""):
        web.between = lambda action, body, answer, bad=bad: (
            {"data": bad} if action == "get_part" else answer
        )
        assert eve("accept", one)[0] == 1
    assert snapshot(other) == before and web.record(one)["state"] == "offered"
    web.between = honest
    assert eve("accept", one)[0] == 0


def test_large_work_goes_in_pieces_and_an_interrupted_one_goes_on(desks, project):  # noqa: F811
    web, ann, eve = desks
    (project / "notes.txt").write_text("".join(f"line {n} {n * n}\n" for n in range(60000)))
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    assert web.record(handoff_id)["bundle"]["parts"] >= 3
    asked: list[int] = []

    def drops(action, body, answer):
        if action == "get_part":
            asked.append(body["seq"])
            if asked == [1, 2, 3]:
                raise httpx.ConnectError("the line dropped")
        return answer

    web.between = drops
    assert eve("accept", handoff_id)[0] == 1 and asked == [1, 2, 3]
    place = worked_on(eve, handoff_id)
    parts = web.record(handoff_id)["bundle"]["parts"]
    assert asked == [1, 2, 3, *range(3, parts + 1)]  # it went on where it stopped
    assert (place / "notes.txt").read_bytes() == (project / "notes.txt").read_bytes()


def test_a_failed_upload_leaves_nothing_waiting(desks):
    web, ann, eve = desks

    def lost(action, body, answer):
        if action == "part":
            raise httpx.ConnectError("the line dropped")
        return answer

    web.between = lost
    code, said = ann("create", "--to", EVE, "--to-computer", eve.id)
    assert code == 1 and "Could not reach" in said
    assert [r["state"] for r in web.rows] == ["cancelled"] and carry.records() == {}


# ---- what is refused ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path, how",
    [
        (".github/workflows/ci.yml", "--allow-file"),
        (".claude/settings.json", "--allow-file"),
        (".gitattributes", "--allow-file"),
        ("CLAUDE.md", "--allow-file"),
        (".env", "--allow-secret"),
        ("deploy/id_rsa", "--allow-secret"),
    ],
)
def test_files_that_run_or_hold_secrets(desks, project, path, how):  # noqa: F811
    web, ann, eve = desks
    (project / path).parent.mkdir(parents=True, exist_ok=True)
    (project / path).write_text("x: 1\n")
    code, said = ann("create", "--to", EVE, "--to-computer", eve.id, "--file", path)
    assert code == 1 and f"{path}: " in said and how in said and web.rows == []
    assert (
        ann("create", "--to", EVE, "--to-computer", eve.id, "--file", path, how, path + "x")[0] == 1
    )
    assert ann("create", "--to", EVE, "--to-computer", eve.id, "--file", path, how, path)[0] == 0
    handoff_id = web.rows[-1]["id"]
    # What the sender let through is still refused on the other computer.
    code, said = eve("accept", handoff_id)
    assert code == 1 and f"{path}: " in said and web.record(handoff_id)["state"] == "offered"
    assert eve("accept", handoff_id, how, path)[0] == 0


def test_what_comes_back_may_not_run_by_itself(desks, project):  # noqa: F811
    web, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    place = worked_on(eve, handoff_id)
    ci = ".github/workflows/ci.yml"
    (place / ci).parent.mkdir(parents=True)
    (place / ci).write_text("on: push\n")
    code, said = eve("return", handoff_id)
    assert code == 1 and ci in said
    code, said = eve("return", handoff_id, "--leave-out", ci, say="n")
    assert code == 1 and "Not sent" in said and ci not in said
    sent_back(web, eve, handoff_id, "--allow-file", ci)
    before = snapshot(project)
    code, said = ann("apply", handoff_id)
    assert code == 1 and ci in said and snapshot(project) == before
    assert ann("apply", handoff_id, "--allow-file", ci)[0] == 0
    assert (project / ci).is_file()


def test_a_secret_stops_it_with_its_file_and_line(desks, project):  # noqa: F811
    web, ann, eve = desks
    (project / "src" / "add.py").write_text(f"a = 1\nkey = '{TOKEN}'\n")
    for args in ([], ["--note", f"use {TOKEN}"], ["--title", TOKEN], ["--test", f"K={TOKEN} x"]):
        code, said = ann("create", "--to", EVE, "--to-computer", eve.id, *args)
        assert code == 1 and "src/add.py:2" in said and TOKEN not in said and web.rows == []
    let = ["--allow-secret", "src/add.py"]
    code, said = ann("create", "--to", EVE, "--to-computer", eve.id, "--note", f"use {TOKEN}", *let)
    assert code == 1 and "the brief:" in said and TOKEN not in said and web.rows == []
    assert ann("create", "--to", EVE, "--to-computer", eve.id, "--allow-secret", "add.py")[0] == 1
    assert ann("create", "--to", EVE, "--to-computer", eve.id, *let)[0] == 0


def test_read_only_work_comes_back_without_changes(desks, project):  # noqa: F811
    web, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id, "--read-only")
    place = worked_on(eve, handoff_id)
    code, said = eve("return", handoff_id, "--note", "Line 6 is missing")
    assert code == 1 and "look only" in said
    (place / "src" / "add.py").write_text((project / "src" / "add.py").read_text())
    assert eve("return", handoff_id, "--note", "Line 6 is missing")[0] == 0


def test_a_folder_that_changed_since(desks, project):  # noqa: F811
    web, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    worked_on(eve, handoff_id)
    sent_back(web, eve, handoff_id)
    (project / "run.sh").write_text("mine\n")
    code, said = ann("apply", handoff_id, "--yes")
    assert code == 1 and "changed since" in said and "  run.sh" in said and "git stash" in said
    assert "src/add.py" not in said
    (project / "src" / "add.py").write_text("mine\n")
    before = snapshot(project)
    code, said = ann("apply", handoff_id, "--yes")
    assert code == 1 and "also came back" in said and "src/add.py" in said
    assert "overwrite" not in said and before == snapshot(project)


def test_a_base_that_is_not_here_stops_before_accepting(desks, project, other):  # noqa: F811
    web, ann, eve = desks
    run(project, "commit", "-qam", "only here")
    (project / "src" / "add.py").write_text("later\n")
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    before = snapshot(other)
    code, said = eve("accept", handoff_id)
    base = run(project, "rev-parse", "HEAD")
    assert code == 1 and base[:12] in said and "git fetch origin" in said
    assert web.record(handoff_id)["state"] == "offered" and snapshot(other) == before
    run(other, "fetch", "-q")
    assert eve("accept", handoff_id)[0] == 0


def test_escape_codes_from_the_other_side_do_nothing(desks):
    web, ann, eve = desks
    evil = "\x1b]0;owned\x07\x1b[2J\r\u202eevil\u2069\x9b1m"
    handoff_id = handed_over(ann, "--to", EVE, "--not-sealed", "--title", f"t{evil}",
                             "--test", f"x{evil}")  # fmt: skip
    web.between = lambda action, body, answer: (
        {**answer, "from": {**answer["from"], "name": evil, "email": evil}}
        if action == "show" else answer
    )  # fmt: skip
    said = [eve("show", handoff_id)[1], eve("list")[1], eve("accept", handoff_id)[1]]
    place = Path(said[-1].split("The work is in ")[1].splitlines()[0])
    (place / "src" / "add.py").write_text(f"x = '{evil}'\n")
    said.append(eve("return", handoff_id, "--note", evil, "--test", evil, "--changed", evil)[1])
    web.ok(EVE, handoff_id)
    said += [ann("show", handoff_id)[1], ann("apply", handoff_id)[1]]
    assert "\\x1b" in said[-1] and "Applied" in said[-1]
    for text in said:
        for bad in "\x1b\x07\r\u202e\u2069\x9b":
            assert bad not in text


def test_files_that_cannot_be_named(desks, project, tmp_path):  # noqa: F811
    web, ann, eve = desks
    (tmp_path / "outside.txt").write_text("x")
    (project / "link").symlink_to(tmp_path / "outside.txt")
    for name in ("../../outside.txt", str(tmp_path / "outside.txt"), "link", "src", "nothing",
                 ".git/config"):  # fmt: skip
        assert ann("create", "--to", EVE, "--to-computer", eve.id, "--file", name)[0] == 1, name
    assert web.rows == []


def test_the_folder_for_it_must_be_new(desks, other, tmp_path):  # noqa: F811
    web, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    place = other.parent / f"project-handoff-{handoff_id[:16]}"
    place.symlink_to(tmp_path)
    assert eve("accept", handoff_id)[0] == 1
    place.unlink()
    for into in (other / "inside", tmp_path, tmp_path / "no" / "x"):
        assert eve("accept", handoff_id, "--into", str(into))[0] == 1
    assert web.record(handoff_id)["state"] == "offered"
    assert eve("accept", handoff_id, "--into", str(tmp_path / "mine"))[0] == 0


def test_ids_that_name_other_files(desks):
    _fake, ann, _eve = desks
    for bad in ("../credentials", "a/b", "", "x" * 65, "seen.json"):
        assert ann("show", bad)[0] == 1 and ann("apply", bad)[0] == 1


# ---- the brief ---------------------------------------------------------------------------------


def test_prompts_go_only_when_asked_for(desks, project, tmp_path):  # noqa: F811
    web, ann, eve = desks
    slug = "".join(c if c.isalnum() else "-" for c in str(project))
    logs = tmp_path / "person" / ".claude" / "projects" / slug
    logs.mkdir(parents=True)
    rows = [
        {"type": "user", "message": {"role": "user", "content": "Write sub, please"}},
        {"type": "user", "isMeta": True, "message": {"content": "caveat"}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "thinking"}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "answer"}]}},
    ]
    (logs / "a.jsonl").write_text("\n".join(map(json.dumps, rows)) + "\nnot json\n")
    assert "Write sub" not in ann("create", "--to", EVE, "--to-computer", eve.id)[1]
    said = ann("create", "--to", EVE, "--to-computer", eve.id, "--include-prompts")[1]
    assert "1. Write sub, please" in said
    assert not any(word in said for word in ("caveat", "thinking", "answer"))
    rows[0]["message"]["content"] = f"the key is {TOKEN}"
    (logs / "a.jsonl").write_text(json.dumps(rows[0]))
    code, said = ann("create", "--to", EVE, "--to-computer", eve.id, "--include-prompts")
    assert code == 1 and TOKEN not in said


def test_the_last_test_is_said_only_as_far_as_it_is_known(tmp_path):
    ran = {"decision": "allow", "reason": "ok: runs cd, pytest", "tool_use_id": "u1",
           "cwd": str(tmp_path / "p" / "src"), "ts": 1000.0}  # fmt: skip
    end = {"decision": "result", "tool_use_id": "u1", "exit_code": 2}
    top = tmp_path / "p"
    said = brief.last_tests([end, ran], top)
    assert "pytest" in said and "exit code 2" in said
    assert "not known" in brief.last_tests([ran], top)
    assert brief.last_tests([end, {**ran, "cwd": str(tmp_path / "other")}], top) == ""
    assert brief.last_tests([end, {**ran, "reason": "ok"}], top) == ""
    words = {"branch": "b", "base": "c", "ahead": 0, "changes": [], "tests": None, "note": ""}
    assert "Last tests: not known" in brief.write(tests_seen="", **words)


# ---- starting an agent -------------------------------------------------------------------------

FAKE_AGENT = """#!{python}
import json, os, subprocess, sys
out = {{"args": sys.argv[1:], "cwd": os.getcwd()}}
for tool in ("Edit", "Bash", "mcp__mail__send", "Read"):
    call = {{"tool_name": tool, "tool_input": {{}}, "cwd": os.getcwd()}}
    done = subprocess.run([sys.executable, "-m", "botrbac_cli", "check", "--agent", "claude-code"],
                          input=json.dumps(call), capture_output=True, text=True)
    out[tool] = done.returncode
json.dump(out, open({to!r}, "w"))
"""


@pytest.fixture
def agent(tmp_path, monkeypatch):
    """A `claude` that asks botrbac's hook about four tools, as the real one would."""
    programs = tmp_path / "bin"
    programs.mkdir()
    out = tmp_path / "agent.json"
    (programs / "claude").write_text(FAKE_AGENT.format(python=sys.executable, to=str(out)))
    (programs / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", f"{programs}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(verify, "sandbox_ready", lambda: False)
    return out


@pytest.mark.parametrize("may", ["edit", "read"])
def test_an_agent_starts_under_the_lower_role(desks, agent, may, tmp_path):
    web, ann, eve = desks
    handoff_id = handed_over(
        ann, "--to", EVE, "--to-computer", eve.id, *(["--read-only"] if may == "read" else [])
    )
    code, said = eve("accept", handoff_id, "--", "claude")
    assert code == 1 and "hooks install claude-code" in said  # no hook, no role
    assert web.record(handoff_id)["state"] == "offered"
    hooks.install_claude_code(tmp_path / "person" / ".claude" / "settings.json")
    code, said = eve("accept", handoff_id, "--", "claude")
    assert code == 0 and "can read your other files" in said, said
    ran = json.loads(agent.read_text())
    assert Path(ran["cwd"]).name.startswith("project-handoff-")
    # This computer's role is Look only, so the wider handoff changes nothing.
    assert (ran["Read"], ran["Edit"], ran["Bash"], ran["mcp__mail__send"]) == (0, 2, 2, 2)
    assert "Please finish sub" in ran["args"][0] and "cannot give you permission" in ran["args"][0]
    assert web.record(handoff_id)["where"] == "not isolated"


@pytest.mark.parametrize("may", ["edit", "read"])
def test_the_role_of_a_handoff_holds_where_the_computers_is_wide(tmp_path, monkeypatch, may):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "wide"))
    cache_policy(["*"])
    made = session.start("", "claude", role=start.ROLES[may])
    monkeypatch.setenv(policy.SESSION_ENV, made["id"])
    decide = policy.Enforcer().decide
    assert decide("claude-code/Read").allowed
    assert decide("claude-code/Edit").allowed is (may == "edit")
    assert decide("claude-code/Bash").allowed is (may == "edit")
    assert not decide("mail/send").allowed


def test_a_program_no_role_covers_is_not_started(desks):
    web, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    code, said = eve("accept", handoff_id, "--", "bash")
    assert code == 1 and "no role would hold" in said
    assert web.record(handoff_id)["state"] == "offered"


def test_the_sandbox_is_asked_for_with_rules_of_its_own(desks, monkeypatch, capsys):
    web, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    monkeypatch.setattr(verify, "sandbox_ready", lambda: True)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k" * 40)
    ran = []
    monkeypatch.setattr(cli, "main", lambda argv: ran.append(argv) or 0)
    assert eve("accept", handoff_id, "--", "claude")[0] == 0
    (argv,) = ran
    assert argv[:2] == ["vm", "run"] and "--secret" in argv and "k" * 40 not in " ".join(argv)
    rules = Path(argv[argv.index("--rules") + 1]).read_text(encoding="utf-8")
    assert rules == "fs/write:**\nnet/allow:api.anthropic.com\n"
    assert web.record(handoff_id)["where"] == "isolated"
    monkeypatch.setattr(cli, "main", lambda argv: 127)  # an image without the agents
    code, said = eve("accept", handoff_id, "--", "claude")
    assert code == 127 and "INSTALL_AGENTS=1" in said
    # The real command takes exactly these words.
    cut = argv.index("--")
    dry = [word for word in argv[:cut] if word != "--use-role"]
    capsys.readouterr()
    assert main([*dry, "--dry-run", *argv[cut:]]) == 0, capsys.readouterr().err


# ---- the hook ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "botrbac handoff apply ho_1", "botrbac --home /x handoff  apply ho_1",
        "python -m botrbac_cli handoff apply ho_1", "cd x && botrbac handoff 'apply' ho_1",
        "bash -c 'botrbac handoff apply ho_1'", "yes | botrbac handoff ap''ply ho_1",
        "botrbac handoff create --to a@b.c --yes", "botrbac handoff create --yes --to a@b.c",
        "botrbac handoff create --to x --allow-secret .env", "botrbac handoff create --auto",
        "botrbac handoff create --to x --allow-file=.envrc",
        "botrbac handoff create --to x --include-prompts", "botrbac handoff return --yes",
        "botrbac handoff accept ho_theirs", "botrbac handoff accept", "botrbac handoff accept $ID",
        "botrbac handoff accept --into ho_mine ho_theirs", "botrbac handoff keys accept t_1",
        "botrbac handoff stop ho_1", "botrbac handoff again ho_1 --note x",
    ],
)  # fmt: skip
def test_the_hook_keeps_these_for_the_person(command, tmp_path, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "h"))
    for name, sender in (("ho_mine", "a"), ("ho_theirs", "b")):
        carry.note_seen([{"id": name, "from": {"email": sender}, "to": {"email": "a"}}])
    assert protect.refusal("Bash", {"command": command}, str(tmp_path))


@pytest.mark.parametrize(
    "command",
    ["botrbac handoff list", "botrbac handoff show ho_1", "botrbac handoff accept ho_mine",
     "botrbac handoff return ho_1 --note 'apply the rest later' --changed a.py",
     "botrbac handoff create --to a@b.c --note done", "botrbac handoff accept --help"],
)  # fmt: skip
def test_the_hook_lets_an_agent_do_these(command, tmp_path, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "h"))
    carry.note_seen([{"id": "ho_mine", "from": {"email": "a"}, "to": {"email": "a"}}])
    assert protect.refusal("Bash", {"command": command}, str(tmp_path)) is None


@pytest.mark.parametrize("short", ["--ye", "--allow-s", "--allow-f", "--include", "--au"])
def test_options_cannot_be_shortened_past_the_hook(short):
    with pytest.raises(SystemExit):
        main(["handoff", "create", "--to", "x", short])


# ---- out of tokens -----------------------------------------------------------------------------


def stopped(folder, monkeypatch, capsys, **payload) -> tuple[str, list]:
    started = []
    monkeypatch.setattr(offer.subprocess, "Popen", lambda argv, **kw: started.append((argv, kw)))
    body = {"hook_event_name": "StopFailure", "cwd": str(folder), **payload}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(body)))
    capsys.readouterr()
    assert check.run("claude-code", None, True, "text") == 0
    return capsys.readouterr().out, started


def test_a_usage_limit_offers_the_command(desks, project, monkeypatch, capsys):  # noqa: F811
    _fake, ann, _eve = desks
    ann.computer.use()
    assert hooks.EVENTS["StopFailure"] == "rate_limit|billing_error"
    hit = "You've hit your session limit \u00b7 resets 3pm"
    out, started = stopped(project, monkeypatch, capsys, error="rate_limit",
                           last_assistant_message=hit)  # fmt: skip
    assert "botrbac handoff create --to" in json.loads(out)["terminalSequence"]
    ((argv, kwargs),) = started
    assert argv[-3:] == ["handoff", "create", "--auto"] and kwargs["cwd"] == str(project)
    out, started = stopped(project, monkeypatch, capsys, error="rate_limit",
                           error_details="429 Too many requests")  # fmt: skip
    assert out and not started  # offered; nothing could be sent by itself
    out, started = stopped(project, monkeypatch, capsys, error="server_error", error_details=hit)
    assert not out and not started
    out, started = stopped(project.parent, monkeypatch, capsys, error="billing_error")
    assert not out and not started  # not in a project


def test_it_sends_by_itself_only_where_that_was_turned_on(desks, project):  # noqa: F811
    web, ann, eve = desks
    assert ann("create", "--auto", say=None)[0] == 0 and web.rows == []
    handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    assert ann("create", "--auto", say=None)[0] == 0 and len(web.rows) == 1
    web.pairing(OWNER_EMAIL, free="on", send="on", out="on")
    assert ann("create", "--auto", say=None)[0] == 0 and len(web.rows) == 2
    assert ann("create", "--auto", say=None)[0] == 0 and len(web.rows) == 2  # the same work
    (project / "src" / "add.py").write_text(f"k = '{TOKEN}'\n")
    assert ann("create", "--auto", say=None)[0] == 1 and len(web.rows) == 2
    (project / "src" / "add.py").write_text("more\n")
    assert ann("create", "--auto", say=None)[0] == 0 and len(web.rows) == 3
    assert all(r["sealed"] and r["state"] == "offered" for r in web.rows)


def test_the_bundle_that_is_kept_is_what_left(desks):
    web, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--not-sealed")
    sent = "".join(web.pieces(handoff_id))
    assert carry.record(handoff_id)["sent"] == sent
    assert bundle.check_code(sent) == web.record(handoff_id)["bundle"]["check"]
