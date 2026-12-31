"""`botrbac handoff create`, `accept`, `return` and `apply`: two computers with their own botrbac
folder, two copies of a real git project, and everything that has to stop them."""

import io
import json
import os
import sys
from pathlib import Path

import pytest

from botrbac_cli import check, hooks, policy, protect, session, state
from botrbac_cli import main as cli
from botrbac_cli.handoffs import brief, bundle, carry, known, offer, start, verify
from botrbac_cli.main import main
from tests.conftest import OWNER_EMAIL
from tests.handoff_fake import FakeHandoffs
from tests.terminal_helpers import cache_policy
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


@pytest.fixture
def desks(site, laptop, project, other, monkeypatch, capsys):  # noqa: F811
    """(fake website, Ann's desk, Eve's desk), with keys that each may read."""
    app, _people = site
    fake, made = FakeHandoffs(), []
    app.state.terminal.sealing_keys.may_read = fake.may_read
    for email, name, folder in ((OWNER_EMAIL, "ann-pc", project), (EVE, "eve-pc", other)):
        computer = laptop(email, name)
        computer.own()
        fake.people[state.read_json("credentials.json")["access_token"]] = (email, computer.id)
        send = computer.client.send

        def routed(request, send=send, **kwargs):
            return fake.handle(request) or send(request, **kwargs)

        computer.client.send = routed
        made.append(Desk(computer, folder, monkeypatch, capsys))
    half_finished(project)
    return fake, *made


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


# ---- there and back ----------------------------------------------------------------------------


@pytest.mark.parametrize("sealed", [True, False])
def test_the_whole_way(desks, project, other, sealed):  # noqa: F811
    fake, ann, eve = desks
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
    (row,) = fake.rows.values()
    handoff_id, pieces = row["id"], "".join(row["pieces"].values())
    everything = json.dumps([row[k] for k in row if k != "pieces"]) + pieces
    assert ("src/add.py" in everything) is not sealed
    assert len(pieces) == row["size"] and len(row["pieces"]) == row["parts"]

    code, said = eve("accept", handoff_id)
    assert code == 0 and label in said and "Tests: pytest -q" in said and row["state"] == "working"
    assert row["check"] in said
    place = other.parent / f"project-handoff-{handoff_id[:16]}"
    assert run(place, "branch", "--show-current") == f"handoff/{handoff_id}"
    now = {k: v for k, v in snapshot(other).items() if not k.startswith(".git/")}
    assert now == {k: v for k, v in theirs.items() if not k.startswith(".git/")}
    (place / "src" / "add.py").write_text(FINISHED)
    code, said = eve("return", "--note", "sub is done", "--changed", "src/add.py", "--test",
                     "pytest -q", "--exit", "0", at=place / "src")  # fmt: skip
    assert code == 0 and "changed  src/add.py  +1" in said and label in said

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
    assert row["state"] == "closed" and row["proof"]["answer"] == "unknown"  # tests not run here
    assert "applied already" in ann("apply", handoff_id)[1]


def test_a_claim_that_is_not_so_is_said(desks):
    fake, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    worked_on(eve, handoff_id)
    assert eve("return", handoff_id, "--changed", "run.sh")[0] == 0
    code, said = ann("apply", handoff_id, say="n")
    assert "Doesn't match" in said and "run.sh" in said


@pytest.mark.parametrize("said", [[], ["--changed", "src/add.py"]])
def test_no_claim_is_not_a_claim_that_nothing_changed(desks, said):
    fake, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--not-sealed")
    worked_on(eve, handoff_id)
    assert eve("return", handoff_id, *said)[0] == 0
    result = fake.rows[handoff_id]["result"]
    assert result.get("claimed", "left out") == (["src/add.py"] if said else "left out")
    code, shown = ann("apply", handoff_id, say="n")
    assert ("did not say which files" in shown) is not bool(said)


def test_sent_back_for_more(desks, project):  # noqa: F811
    fake, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    place = worked_on(eve, handoff_id)
    assert eve("return", handoff_id)[0] == 0
    code, said = ann("again", handoff_id, "--note", "Add mul")
    assert code == 0 and "not sealed" in said
    assert "Add mul" in eve("show", handoff_id)[1]
    (place / "src" / "add.py").write_text(FINISHED + "\n\ndef mul(a, b):\n    return a * b\n")
    assert eve("return", handoff_id)[0] == 0
    assert ann("apply", handoff_id)[0] == 0
    assert "def mul" in (project / "src" / "add.py").read_text()


def test_without_a_person_nothing_leaves_or_comes_in(desks, project, other):  # noqa: F811
    fake, ann, eve = desks
    code, said = ann("create", "--to", EVE, "--to-computer", eve.id, say=None)
    assert code == 1 and "needs a person" in said and fake.rows == {}
    assert ann("create", "--to", EVE, "--to-computer", eve.id, say="n")[0] == 1
    assert_only_an_empty_draft(fake, 0)
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    before = snapshot(other)
    for say in (None, "n"):
        assert eve("accept", handoff_id, say=say)[0] == 1
        assert fake.rows[handoff_id]["state"] == "offered" and snapshot(other) == before
    worked_on(eve, handoff_id)
    assert eve("return", handoff_id, say=None)[0] == 1
    fake.mode = "free"
    assert eve("return", handoff_id, say=None)[0] == 0
    before = snapshot(project)
    assert ann("apply", handoff_id, say=None)[0] == 1 and snapshot(project) == before


def test_an_agent_accepts_the_persons_own_and_what_they_let_in(desks):
    fake, ann, eve = desks
    fake.auto_accept = True
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    assert eve("accept", handoff_id, say=None)[0] == 0
    assert carry.agent_may_accept(handoff_id) and not carry.agent_may_accept("ho_other")


def test_to_another_computer_of_your_own(laptop, desks):  # noqa: F811
    fake, ann, _eve = desks
    second = laptop(OWNER_EMAIL, "desk")
    second.own()
    code, said = ann("create", "--to", "desk")
    assert code == 0 and carry.SEALED in said
    (row,) = fake.rows.values()
    assert row["to"]["terminal"] == second.id


def test_stop_and_decline(desks, other):  # noqa: F811
    fake, ann, eve = desks
    one, two = (
        handed_over(ann, "--to", EVE, "--to-computer", eve.id),
        handed_over(ann, "--to", EVE, "--to-computer", eve.id),
    )
    assert eve("decline", one, say="n")[0] == 1 and fake.rows[one]["state"] == "offered"
    assert eve("decline", one)[0] == 0 and fake.rows[one]["state"] == "declined"
    place = worked_on(eve, two)
    code, said = eve("stop", two)
    assert code == 0 and str(place) in said and place.is_dir()
    assert ann("apply", two)[0] == 1 and "cancelled" in ann("list")[1]


# ---- who it is sealed to -----------------------------------------------------------------------


def test_a_known_computer_is_sealed_to_and_never_quietly_not(desks, site):  # noqa: F811
    fake, ann, eve = desks
    code, said = ann("create", "--to", EVE)  # nobody met yet: said plainly
    assert code == 0 and carry.ENCRYPTED in said
    assert ann("create", "--to", EVE, "--sealed")[0] == 1
    handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    code, said = ann("create", "--to", EVE)
    assert code == 0 and carry.SEALED in said
    count = len(fake.rows)
    site[0].state.terminal.sealing_keys.may_read = lambda caller, asked: caller.id == asked.id
    code, said = ann("create", "--to", EVE)
    assert code == 1 and "no key" in said and carry.ENCRYPTED not in said
    assert_only_an_empty_draft(fake, count)


def assert_only_an_empty_draft(fake, count: int) -> None:
    """One more than `count`: it was stopped, and never held a word or a piece of the work."""
    assert len(fake.rows) == count + 1
    row = list(fake.rows.values())[-1]
    assert (row["state"], row["pieces"], row["brief"]) == ("cancelled", {}, "")
    assert row["title"] == "Sealed handoff" and "files" not in row


def test_the_words_are_shown_before_the_question(desks):
    fake, ann, eve = desks
    code, said = ann("create", "--to", EVE, "--to-computer", eve.id, say="n")
    assert code == 1 and "You have not compared the words" in said and "Not sent." in said
    assert_only_an_empty_draft(fake, 0)


def test_a_bare_id_is_enough_once_that_computer_was_met(desks):
    fake, ann, eve = desks
    code, said = ann("create", "--to", eve.id)
    assert code == 1 and f"--to ADDRESS --to-computer {eve.id}" in said and fake.rows == {}
    handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    handoff_id = handed_over(ann, "--to", eve.id)
    assert fake.rows[handoff_id]["to"]["email"] == EVE and fake.rows[handoff_id]["sealed"]


def test_what_goes_to_another_person_waits_for_the_ok_on_the_website(desks):
    fake, ann, eve = desks
    fake.waits = True
    code, said = ann("create", "--to", EVE, "--to-computer", eve.id)
    ((handoff_id, row),) = fake.rows.items()
    link = f"It waits for your OK: https://bot.test/handoffs/{handoff_id}"
    assert code == 0 and link in said and "Sent" not in said and row["state"] == "draft"
    assert EVE in said and "You have not compared the words" in said
    row["state"] = "offered"
    worked_on(eve, handoff_id)
    code, said = eve("return", handoff_id)
    assert code == 0 and link in said and "Sent back" not in said
    code, said = ann("again", handoff_id, "--note", "more")
    assert code == 0 and link in said and "Sent back" not in said


def test_a_changed_key_stops_both_ways(desks, project):  # noqa: F811
    fake, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    worked_on(eve, handoff_id)
    assert eve("return", handoff_id)[0] == 0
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
    assert_only_an_empty_draft(fake, 1)


def test_the_website_cannot_take_the_seal_off(desks, project):  # noqa: F811
    fake, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    worked_on(eve, handoff_id)
    fake.rows[handoff_id]["sealed"] = False
    code, said = eve("return", handoff_id)
    assert code == 1 and "came sealed" in said
    fake.rows[handoff_id]["sealed"] = True
    assert eve("return", handoff_id)[0] == 0
    fake.rows[handoff_id]["sealed"] = False
    before = snapshot(project)
    code, said = ann("apply", handoff_id)
    assert code == 1 and "You sealed it" in said and snapshot(project) == before


def test_a_box_that_was_changed_or_swapped_is_not_opened(desks, other):  # noqa: F811
    fake, ann, eve = desks
    one, two = (
        handed_over(ann, "--to", EVE, "--to-computer", eve.id),
        handed_over(ann, "--to", EVE, "--to-computer", eve.id),
    )
    before = snapshot(other)
    pieces = fake.rows[one]["pieces"]
    good = pieces["out", 1, 1]
    for bad in (good[:-8] + "AAAAAAA=", fake.rows[two]["pieces"]["out", 1, 1], "{}", ""):
        pieces["out", 1, 1] = bad
        assert eve("accept", one)[0] == 1
    assert snapshot(other) == before and fake.rows[one]["state"] == "offered"
    pieces["out", 1, 1] = good
    assert eve("accept", one)[0] == 0


def test_large_work_goes_in_pieces_and_an_interrupted_one_goes_on(desks, project):  # noqa: F811
    fake, ann, eve = desks
    (project / "notes.txt").write_text("".join(f"line {n} {n * n}\n" for n in range(60000)))
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    row = fake.rows[handoff_id]
    assert row["parts"] >= 3
    third = row["pieces"].pop(("out", 1, 3))
    assert eve("accept", handoff_id)[0] == 1
    row["pieces"]["out", 1, 3] = third
    place = worked_on(eve, handoff_id)
    assert (place / "notes.txt").read_bytes() == (project / "notes.txt").read_bytes()


def test_a_failed_upload_leaves_nothing_waiting(desks):
    fake, ann, eve = desks

    def lost(action, body, answer):
        if action == "part":
            raise httpx_error()
        return answer

    fake.between = lost
    code, said = ann("create", "--to", EVE, "--to-computer", eve.id)
    assert code == 1 and "Could not reach" in said
    assert [r["state"] for r in fake.rows.values()] == ["cancelled"] and carry.records() == {}


def httpx_error():
    import httpx

    return httpx.ConnectError("the line dropped")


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
    fake, ann, eve = desks
    (project / path).parent.mkdir(parents=True, exist_ok=True)
    (project / path).write_text("x: 1\n")
    code, said = ann("create", "--to", EVE, "--to-computer", eve.id, "--file", path)
    assert code == 1 and f"{path}: " in said and how in said and fake.rows == {}
    assert (
        ann("create", "--to", EVE, "--to-computer", eve.id, "--file", path, how, path + "x")[0] == 1
    )
    assert ann("create", "--to", EVE, "--to-computer", eve.id, "--file", path, how, path)[0] == 0
    (handoff_id,) = fake.rows
    # What the sender let through is still refused on the other computer.
    code, said = eve("accept", handoff_id)
    assert code == 1 and f"{path}: " in said and fake.rows[handoff_id]["state"] == "offered"
    assert eve("accept", handoff_id, how, path)[0] == 0


def test_what_comes_back_may_not_run_by_itself(desks, project):  # noqa: F811
    fake, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    place = worked_on(eve, handoff_id)
    ci = ".github/workflows/ci.yml"
    (place / ci).parent.mkdir(parents=True)
    (place / ci).write_text("on: push\n")
    code, said = eve("return", handoff_id)
    assert code == 1 and ci in said
    code, said = eve("return", handoff_id, "--leave-out", ci, say="n")
    assert code == 1 and "Not sent" in said and ci not in said
    assert eve("return", handoff_id, "--allow-file", ci)[0] == 0
    before = snapshot(project)
    code, said = ann("apply", handoff_id)
    assert code == 1 and ci in said and snapshot(project) == before
    assert ann("apply", handoff_id, "--allow-file", ci)[0] == 0
    assert (project / ci).is_file()


def test_a_secret_stops_it_with_its_file_and_line(desks, project):  # noqa: F811
    fake, ann, eve = desks
    (project / "src" / "add.py").write_text(f"a = 1\nkey = '{TOKEN}'\n")
    for args in ([], ["--note", f"use {TOKEN}"], ["--title", TOKEN], ["--test", f"K={TOKEN} x"]):
        code, said = ann("create", "--to", EVE, "--to-computer", eve.id, *args)
        assert code == 1 and "src/add.py:2" in said and TOKEN not in said and fake.rows == {}
    let = ["--allow-secret", "src/add.py"]
    code, said = ann("create", "--to", EVE, "--to-computer", eve.id, "--note", f"use {TOKEN}", *let)
    assert code == 1 and "the brief:" in said and TOKEN not in said and fake.rows == {}
    assert ann("create", "--to", EVE, "--to-computer", eve.id, "--allow-secret", "add.py")[0] == 1
    assert ann("create", "--to", EVE, "--to-computer", eve.id, *let)[0] == 0


def test_read_only_work_comes_back_without_changes(desks, project):  # noqa: F811
    fake, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id, "--read-only")
    place = worked_on(eve, handoff_id)
    code, said = eve("return", handoff_id, "--note", "Line 6 is missing")
    assert code == 1 and "look only" in said
    (place / "src" / "add.py").write_text((project / "src" / "add.py").read_text())
    assert eve("return", handoff_id, "--note", "Line 6 is missing")[0] == 0


def test_a_folder_that_changed_since(desks, project):  # noqa: F811
    fake, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    worked_on(eve, handoff_id)
    assert eve("return", handoff_id)[0] == 0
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
    fake, ann, eve = desks
    run(project, "commit", "-qam", "only here")
    (project / "src" / "add.py").write_text("later\n")
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    before = snapshot(other)
    code, said = eve("accept", handoff_id)
    base = run(project, "rev-parse", "HEAD")
    assert code == 1 and base[:12] in said and "git fetch origin" in said
    assert fake.rows[handoff_id]["state"] == "offered" and snapshot(other) == before
    run(other, "fetch", "-q")
    assert eve("accept", handoff_id)[0] == 0


def test_escape_codes_from_the_other_side_do_nothing(desks):
    fake, ann, eve = desks
    evil = "\x1b]0;owned\x07\x1b[2J\r\u202eevil\u2069\x9b1m"
    handoff_id = handed_over(ann, "--to", EVE, "--not-sealed", "--title", f"t{evil}",
                             "--test", f"x{evil}")  # fmt: skip
    fake.rows[handoff_id]["from"]["name"] = evil
    said = [eve("show", handoff_id)[1], eve("list")[1], eve("accept", handoff_id)[1]]
    place = Path(said[-1].split("The work is in ")[1].splitlines()[0])
    (place / "src" / "add.py").write_text(f"x = '{evil}'\n")
    said.append(eve("return", handoff_id, "--note", evil, "--test", evil, "--changed", evil)[1])
    said += [ann("show", handoff_id)[1], ann("apply", handoff_id)[1]]
    assert "\\x1b" in said[-1] and "Applied" in said[-1]
    for text in said:
        for bad in "\x1b\x07\r\u202e\u2069\x9b":
            assert bad not in text


def test_files_that_cannot_be_named(desks, project, tmp_path):  # noqa: F811
    fake, ann, eve = desks
    (tmp_path / "outside.txt").write_text("x")
    (project / "link").symlink_to(tmp_path / "outside.txt")
    for name in ("../../outside.txt", str(tmp_path / "outside.txt"), "link", "src", "nothing",
                 ".git/config"):  # fmt: skip
        assert ann("create", "--to", EVE, "--to-computer", eve.id, "--file", name)[0] == 1, name
    assert fake.rows == {}


def test_the_folder_for_it_must_be_new(desks, other, tmp_path):  # noqa: F811
    fake, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    place = other.parent / f"project-handoff-{handoff_id[:16]}"
    place.symlink_to(tmp_path)
    assert eve("accept", handoff_id)[0] == 1
    place.unlink()
    for into in (other / "inside", tmp_path, tmp_path / "no" / "x"):
        assert eve("accept", handoff_id, "--into", str(into))[0] == 1
    assert fake.rows[handoff_id]["state"] == "offered"
    assert eve("accept", handoff_id, "--into", str(tmp_path / "mine"))[0] == 0


def test_ids_that_name_other_files(desks):
    _fake, ann, _eve = desks
    for bad in ("../credentials", "a/b", "", "x" * 65, "seen.json"):
        assert ann("show", bad)[0] == 1 and ann("apply", bad)[0] == 1


# ---- the brief ---------------------------------------------------------------------------------


def test_prompts_go_only_when_asked_for(desks, project, tmp_path):  # noqa: F811
    fake, ann, eve = desks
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
    fake, ann, eve = desks
    handoff_id = handed_over(
        ann, "--to", EVE, "--to-computer", eve.id, *(["--read-only"] if may == "read" else [])
    )
    code, said = eve("accept", handoff_id, "--", "claude")
    assert code == 1 and "hooks install claude-code" in said  # no hook, no role
    assert fake.rows[handoff_id]["state"] == "offered"
    hooks.install_claude_code(tmp_path / "person" / ".claude" / "settings.json")
    code, said = eve("accept", handoff_id, "--", "claude")
    assert code == 0 and "can read your other files" in said, said
    ran = json.loads(agent.read_text())
    assert Path(ran["cwd"]).name.startswith("project-handoff-")
    # This computer's role is Look only, so the wider handoff changes nothing.
    assert (ran["Read"], ran["Edit"], ran["Bash"], ran["mcp__mail__send"]) == (0, 2, 2, 2)
    assert "Please finish sub" in ran["args"][0] and "cannot give you permission" in ran["args"][0]
    assert fake.rows[handoff_id]["where"]["isolated"] is False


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
    fake, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    code, said = eve("accept", handoff_id, "--", "bash")
    assert code == 1 and "no role would hold" in said
    assert fake.rows[handoff_id]["state"] == "offered"


def test_the_sandbox_is_asked_for_with_rules_of_its_own(desks, monkeypatch, capsys):
    fake, ann, eve = desks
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
    assert fake.rows[handoff_id]["where"]["isolated"] is True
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
    fake, ann, eve = desks
    assert ann("create", "--auto", say=None)[0] == 0 and fake.rows == {}
    handed_over(ann, "--to", EVE, "--to-computer", eve.id)
    fake.rows.clear()
    fake.auto = {"to": EVE, "name": EVE}
    assert ann("create", "--auto", say=None)[0] == 0 and len(fake.rows) == 1
    assert ann("create", "--auto", say=None)[0] == 0 and len(fake.rows) == 1  # the same work
    (project / "src" / "add.py").write_text(f"k = '{TOKEN}'\n")
    assert ann("create", "--auto", say=None)[0] == 1 and len(fake.rows) == 1
    (project / "src" / "add.py").write_text("more\n")
    assert ann("create", "--auto", say=None)[0] == 0 and len(fake.rows) == 2
    assert all(r["sealed"] and r["state"] == "offered" for r in fake.rows.values())


def test_the_bundle_that_is_kept_is_what_left(desks):
    fake, ann, eve = desks
    handoff_id = handed_over(ann, "--to", EVE, "--not-sealed")
    sent = "".join(fake.rows[handoff_id]["pieces"].values())
    assert carry.record(handoff_id)["sent"] == sent
    assert bundle.check_code(sent) == fake.rows[handoff_id]["check"]
