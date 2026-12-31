"""Code that came back, checked by git on the sender's computer (botrbac_cli/handoffs/verify.py)."""

import os
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from botrbac_cli.handoffs import bundle, report, verify
from botrbac_cli.handoffs.bundle import Bundle, Untracked
from botrbac_cli.handoffs.report import Report
from botrbac_cli.handoffs.worktree import Repo, Scratch, put_in_place

TESTS = "python3 test_sum.py"
BOTH = ["one.py", "two.py"]


def git(folder: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    who = ["-c", "user.name=Ann", "-c", "user.email=ann@example.com"]
    done = subprocess.run(  # noqa: S603 - fixed arguments
        ["git", *who, *args],  # noqa: S607
        cwd=folder,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


class Project:
    """Ann's project, halfway through some work, and Ben's copy of it as he received it."""

    def __init__(self, tmp: Path) -> None:
        self.ann, self.ben = tmp / "ann", tmp / "ben"
        self.ann.mkdir()
        git(self.ann, "init", "-q", "-b", "main")
        for name in ("one.py", "two.py", "three.py", "keep.py"):
            (self.ann / name).write_text(f"# {name}\nvalue = 1\n")
        (self.ann / "test_sum.py").write_text("import one\nassert one.value == 2\n")
        git(self.ann, "add", "-A")
        git(self.ann, "commit", "-q", "-m", "start")
        git(tmp, "clone", "-q", str(self.ann), str(self.ben))
        for folder in (self.ann, self.ben):
            (folder / "two.py").write_text("# two.py, halfway\nvalue = 1\n")
            (folder / "notes.txt").write_text("still to do\n")
        base = git(self.ann, "rev-parse", "HEAD")
        with Scratch(Repo.at(self.ann)) as s:
            tree = s.now(["notes.txt"])
            tracked = s.now()
            self.sent = Bundle(
                base=base, tree=tree, patch=s.patch(base, tracked),
                untracked=(Untracked("notes.txt", "100644", b"still to do\n"),),
                tests={"command": TESTS, "exit": 1},
            )  # fmt: skip

    def back(self, exit: int = 0, **more: Any) -> Bundle:
        """What Ben returns: his folder as it is, against what he was sent."""
        with Scratch(Repo.at(self.ben)) as s:
            s.tree_of(self.sent)
            tree, _ = s.folder(self.ben, self.sent.tree)
            made = Bundle(
                base=self.sent.base, over=self.sent.tree, tree=tree,
                patch=s.patch(self.sent.tree, tree), tests={"command": TESTS, "exit": exit},
            )  # fmt: skip
        return replace(made, **more)

    def check(self, claimed: Any, back: Bundle | None = None, tests: bool = True,
              **more: Any) -> Report:  # fmt: skip
        before = self.state()
        found = verify.check(self.sent, back or self.back(), claimed, self.ann, tests, **more)
        assert self.state() == before, "a check changed the sender's folder or repository"
        return found

    def state(self) -> dict[str, bytes]:
        every = (p for p in self.ann.rglob("*") if p.is_file() and not p.is_symlink())
        return {str(p.relative_to(self.ann)): p.read_bytes() for p in every}


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Project:
    monkeypatch.setattr(verify, "sandbox_ready", lambda: False)
    return Project(tmp_path)


def finish(project: Project) -> None:
    (project.ben / "one.py").write_text("# one.py\nvalue = 2\n")
    (project.ben / "two.py").write_text("# two.py, done\nvalue = 1\n")


def kinds(found: Report) -> list[tuple[str, str]]:
    return [(d.kind, d.item) for d in found.differences]


# ---- the claim -----------------------------------------------------------------------


def test_all_checked_and_as_they_said_matches(project: Project) -> None:
    finish(project)
    found = project.check(BOTH)
    assert found.as_dict() == {"answer": "matches", "differences": [], "skipped": []}


def test_two_claimed_and_three_changed_names_the_third(project: Project) -> None:
    finish(project)
    (project.ben / "three.py").write_text("import os\n")
    found = project.check(BOTH)
    assert found.answer == "differs"
    assert kinds(found) == [("changed_not_claimed", "three.py")]
    assert report.text(found) == "Doesn't match\n  - three.py: changed, but they did not say so."


def test_a_file_changed_back_and_an_empty_claim(project: Project) -> None:
    (project.ben / "one.py").write_text("x\n")
    git(project.ben, "checkout", "one.py")
    assert kinds(project.check(["one.py"], project.back(exit=1))) == [
        ("claimed_not_changed", "one.py")
    ]
    assert project.check([], project.back(exit=1)).answer == "matches"
    finish(project)
    assert kinds(project.check([])) == [("changed_not_claimed", name) for name in BOTH]
    assert project.check(None).answer == "unknown"


def test_new_removed_and_renamed_files_are_each_named(project: Project) -> None:
    (project.ben / "one.py").rename(project.ben / "uno.py")
    (project.ben / "added.bin").write_bytes(b"\x00\xff" * 50)
    back = project.back(exit=1)
    found = project.check(["uno.py"], back)
    assert [(d.kind, d.item, d.found) for d in found.differences] == [
        ("changed_not_claimed", "added.bin", "changed"),
        ("changed_not_claimed", "one.py", "removed"),
    ]
    assert project.check(["uno.py", "one.py", "added.bin"], back).answer == "matches"


@pytest.mark.parametrize("spelled", ["./one.py", "one.py ", "x/../one.py", ".//one.py"])
def test_another_spelling_of_a_path_is_that_file(project: Project, spelled: str) -> None:
    finish(project)
    assert project.check([spelled, "one.py", "two.py", "two.py"]).answer == "matches"


@pytest.mark.parametrize("made_up", ["ONE.py", "../one.py", "/etc/passwd", "", 5, None, "a\0b"])
def test_a_claim_of_a_file_that_did_not_change(project: Project, made_up: object) -> None:
    finish(project)
    found = project.check([made_up, *BOTH])
    assert [d.kind for d in found.differences] == ["claimed_not_changed"]


def test_letters_that_look_alike_cover_one_file_only() -> None:
    composed, apart = "caf\u00e9.txt", "cafe\u0301.txt"
    entry = ("100644", "0" * 40)

    def against(real: list[str], claimed: list[str]) -> list[tuple[str, str]]:
        found = verify._against_claim(dict.fromkeys(real, entry), claimed, [])
        return [(d.kind, d.item) for d in found]

    assert against([apart], [composed]) == []
    assert against([apart, composed], [composed]) == [("changed_not_claimed", apart)]


def test_a_huge_claim_cannot_push_out_the_truth(project: Project) -> None:
    finish(project)
    found = project.check([f"f{n}" for n in range(50_000)])
    assert kinds(found)[:2] == [("changed_not_claimed", name) for name in BOTH]
    assert len(found.differences) == report.MAX_LISTED


# ---- not theirs to change --------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "secret"),
    [(".github/workflows/ci.yml", False), (".claude/settings.json", False), (".envrc", False),
     (".env", True), ("keys/id_rsa", True)],
)  # fmt: skip
def test_a_file_that_runs_later_or_holds_secrets_is_outside(
    project: Project, path: str, secret: bool
) -> None:
    (project.ben / path).parent.mkdir(parents=True, exist_ok=True)
    (project.ben / path).write_text("x\n")
    back = project.back(exit=1)
    assert kinds(project.check([path], back)) == [("outside", path)]
    # The person can let one exact file through.
    let = {"secret": [path]} if secret else {"allowed": [path]}
    assert project.check([path], back, **let).answer == "matches"


def test_what_was_handed_over_to_read_was_not_to_be_changed(project: Project) -> None:
    finish(project)
    project.sent = replace(project.sent, may="read")
    assert kinds(project.check(BOTH)) == [("outside", name) for name in BOTH]


def test_a_link_is_never_a_match(project: Project) -> None:
    (project.ben / "link").symlink_to("/etc/passwd")
    found = project.check(["link"], project.back(exit=1), allowed=["link"])
    assert found.answer == "differs"


# ---- the tests ------------------------------------------------------------------------


def test_tests_not_run_again_is_never_a_match(project: Project) -> None:
    finish(project)
    found = project.check(BOTH, tests=False)
    assert found.answer == "unknown"
    assert report.text(found) == (
        "Couldn't check\nNot checked:\n  - The tests were not run again here."
    )


def test_their_test_result_is_not_taken_on_trust(project: Project) -> None:
    (project.ben / "one.py").write_text("# one.py\nvalue = 3\n")
    found = project.check(["one.py"])
    assert [(d.kind, d.said, d.found) for d in found.differences] == [
        ("tests_failed", "passed", "failed")
    ]
    assert project.check(["one.py"], project.back(exit=1)).answer == "matches"
    silent = project.back(tests=None)
    assert [d.kind for d in project.check(["one.py"], silent).differences] == ["tests_failed"]


def test_only_the_senders_own_command_is_ever_run(project: Project, tmp_path: Path) -> None:
    finish(project)
    mark = tmp_path / "ran"
    theirs = project.back(tests={"command": f"touch {mark}", "exit": 0})
    ran: list[str] = []

    def runner(command: str, folder: Path) -> verify.Ran:
        ran.append(command)
        return verify.run_here(command, folder)

    assert project.check(BOTH, theirs, runner=runner).answer == "matches"
    assert ran == [TESTS]
    project.sent = replace(project.sent, tests=None)
    assert project.check(BOTH, theirs, runner=runner).answer == "unknown"
    assert ran == [TESTS] and not mark.exists()


def test_the_tests_get_none_of_your_keys_and_leave_nothing_running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MY_API_KEY", "value")
    assert verify.run_here('test -z "$MY_API_KEY"', tmp_path) == verify.Ran(0)
    assert verify.run_here("no-such-program-here", tmp_path).code is None
    monkeypatch.setattr(verify, "TEST_SECONDS", 0.3)
    ran = verify.run_here("echo $$ > pid; (echo $BASHPID; sleep 60) & sleep 60", tmp_path)
    assert ran.code is None and "had not ended" in ran.why
    group = int((tmp_path / "pid").read_text())
    states = [
        stat.read_text().rsplit(")", 1)[1].split()
        for stat in Path("/proc").glob("[0-9]*/stat")
        if stat.exists()
    ]
    assert not [s for s in states if int(s[2]) == group and s[0] != "Z"]


def test_the_sandbox_is_used_when_it_is_set_up(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    finish(project)
    lines: list[list[str]] = []
    monkeypatch.setattr(verify, "sandbox_ready", lambda: True)
    monkeypatch.setattr(verify, "_run", lambda line, *_: lines.append(line) or verify.Ran(0))
    assert project.check(BOTH).answer == "matches"
    (line,) = lines
    assert line[1:5] == ["-m", "botrbac_cli", "vm", "run"]
    assert line[line.index("--network") + 1] == "none"
    assert line[-3:] == ["sh", "-c", TESTS]


# ---- your folder, meanwhile -----------------------------------------------------------


def test_your_own_edit_meanwhile_is_its_own_case(project: Project) -> None:
    finish(project)
    with (project.ann / "one.py").open("a") as out:
        out.write("# mine\n")
    found = project.check(BOTH)
    assert kinds(found) == [("changed_by_others", "one.py")]
    assert found.differences[0].by_others
    assert "you or someone else" in report.text(found)


def test_already_applied_is_not_called_a_match(project: Project) -> None:
    finish(project)
    back = project.back()
    assert put_in_place(Repo.at(project.ann), project.sent, back) == BOTH
    found = project.check(BOTH, back)
    assert found.answer == "unknown" and "already" in found.skipped[0]


# ---- hashes, bases and patches ----------------------------------------------------------


@pytest.mark.parametrize(
    ("spoil", "kind"),
    [
        (lambda b: replace(b, base="f" * 40), "other_base"),
        (lambda b: replace(b, over="f" * 40), "not_as_sent"),
        (lambda b: replace(b, tree="f" * 40), "does_not_apply"),
        (lambda b: replace(b, patch=b.patch.replace(b"value = 1", b"value = 7")), "does_not_apply"),
        (lambda b: replace(b, untracked=(Untracked("../x", "100644", b""),)), "does_not_apply"),
        (lambda b: replace(b, untracked=(Untracked(".git/config", "100644", b""),)),
         "does_not_apply"),
    ],
)  # fmt: skip
def test_a_result_that_is_not_what_it_says(
    project: Project, spoil: Callable[[Bundle], Bundle], kind: str
) -> None:
    finish(project)
    found = project.check(BOTH, spoil(project.back()))
    assert [d.kind for d in found.differences] == [kind]


def test_a_base_commit_that_is_not_here(project: Project, tmp_path: Path) -> None:
    finish(project)
    back = project.back()
    empty = tmp_path / "other"
    empty.mkdir()
    git(empty, "init", "-q")
    found = verify.check(project.sent, back, BOTH, empty, True)
    assert found.answer == "unknown" and "not in this copy" in found.skipped[0]
    outside = tmp_path / "no-project"
    outside.mkdir()
    assert verify.check(project.sent, back, BOTH, outside, True).answer == "unknown"
    assert verify.at_accept(project.sent, empty).answer == "unknown"


def test_what_was_received_is_what_was_sent(project: Project) -> None:
    received = bundle.load(bundle.dump(project.sent))
    assert verify.at_accept(received, project.ben).answer == "matches"
    changed = replace(received, patch=received.patch.replace(b"halfway", b"hacked."))
    assert kinds(verify.at_accept(changed, project.ben)) == [("not_as_sent", "")]


def test_the_projects_own_git_settings_run_nothing(project: Project, tmp_path: Path) -> None:
    finish(project)
    back = project.back()
    mark = tmp_path / "ran"
    for key in ("core.fsmonitor", "filter.x.smudge", "filter.x.clean", "diff.external"):
        git(project.ann, "config", key, f"touch {mark}")
    (project.ann / ".git" / "info" / "attributes").write_text("* filter=x\n")
    assert project.check(BOTH, back).answer == "matches"
    assert not mark.exists()
