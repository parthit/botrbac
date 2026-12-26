"""Merging a release pull request publishes it: `scripts/release.py bump` writes the version,
and scripts/tag-release (tag-release.yml, after CI passes on main) tags it and starts the
release. The script runs here on real git repositories, with a stand-in for `gh`."""

import os
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"
sys.path.insert(0, str(REPO / "scripts"))
import release  # noqa: E402

FILES = sorted({name for name, _ in release.VERSION_PLACES} | {"CHANGELOG.md"})
DAY = date(2027, 1, 5)


# ---- bump ------------------------------------------------------------------------------


@pytest.fixture
def tree(tmp_path) -> Path:
    """The files a release changes, as they are now, with one line under Unreleased."""
    root = tmp_path / "tree"
    for name in FILES:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / name, root / name)
    _unreleased(root, "### Fixed\n\n- A thing.")
    return root


def _unreleased(root: Path, body: str) -> None:
    path = root / "CHANGELOG.md"
    head, rest = path.read_text().split("\n## [Unreleased]\n", 1)
    rest = rest[re.search(r"^## \[\d", rest, re.M).start() :]
    path.write_text(f"{head}\n## [Unreleased]\n\n{body}\n\n{rest}")


def test_bump_writes_the_version_everywhere_and_dates_the_changelog(tree) -> None:
    old, new = release.bump("minor", tree, DAY)
    assert release.problems(f"v{new}", tree) == []
    day, notes = release.changelog_section(new, tree)
    assert (day, notes) == ("2027-01-05", "### Fixed\n\n- A thing.")
    assert release.changelog_section("Unreleased", tree) == ("", "")
    changelog = (tree / "CHANGELOG.md").read_text()
    assert f"/compare/v{new}...main\n[{new}]: {release.REPO_URL}/compare/v{old}...v{new}\n" in (
        changelog
    )
    assert f"Version {new}. Releases" in (tree / "README.md").read_text()
    # Nothing left to release: a second run changes nothing.
    with pytest.raises(ValueError, match="nothing under Unreleased"):
        release.bump("minor", tree, DAY)


def test_bump_writes_nothing_when_a_file_is_not_as_expected(tree) -> None:
    readme = tree / "README.md"
    readme.write_text(readme.read_text().replace("Releases are tags", "Tags are releases"))
    before = {name: (tree / name).read_text() for name in FILES}
    with pytest.raises(ValueError, match="README.md should say"):
        release.bump("patch", tree, DAY)
    assert {name: (tree / name).read_text() for name in FILES} == before


@pytest.mark.parametrize(
    ("current", "wanted", "notes", "expected"),
    [
        ("0.4.0", "auto", "### Fixed\n\n- x", "0.4.1"),
        ("0.4.0", "auto", "### Changed\n\n- see ### Upgrading", "0.4.1"),
        ("0.4.3", "auto", "### Upgrading\n\n- x\n\n### Fixed\n\n- y", "0.5.0"),
        ("0.4.0", "auto", "### Removed\n\n- x", "0.5.0"),
        ("0.9.9", "minor", "", "0.10.0"),
        ("1.2.3", "patch", "", "1.2.4"),
        ("0.4.0", "1.0.0", "", "1.0.0"),
    ],
)
def test_next_version(current, wanted, notes, expected) -> None:
    assert release.next_version(current, wanted, notes) == expected


@pytest.mark.parametrize("wanted", ["0.4.0", "0.3.9", "v0.5.0", "major", "0.5", "0.5.0; id"])
def test_next_version_refuses_one_that_is_not_later_or_not_a_version(wanted) -> None:
    with pytest.raises(ValueError, match="does not come after|is not minor"):
        release.next_version("0.4.0", wanted, "")


def test_from_1_0_the_version_is_a_person_s_choice() -> None:
    with pytest.raises(ValueError, match="say which"):
        release.next_version("1.0.0", "auto", "### Fixed")


# ---- scripts/tag-release ---------------------------------------------------------------

# Answers as GitHub would: `released` and `runs` are files the test makes. A tag asked for is
# made in the origin repository, as the real call does.
GH = """#!/usr/bin/env bash
echo "$*" >> "$FAKE/calls"
case "$*" in
  *releases/tags/*) [ -e "$FAKE/released" ] ;;
  *release.yml/runs*) cat "$FAKE/runs" 2>/dev/null || echo 0 ;;
  *git/refs*) for a in "$@"; do case "$a" in ref=*) r=${a#ref=} ;; sha=*) s=${a#sha=} ;; esac; done
    git -C "$FAKE/origin" update-ref "$r" "$s" ;;
  *dispatches*) [ ! -e "$FAKE/down" ] ;;
  *) echo "unexpected: $*" >&2; exit 9 ;;
esac
"""


class Repo:
    """A clone of a small origin that holds what the script reads."""

    def __init__(self, root: Path):
        self.root, self.origin, self.work = root, root / "origin", root / "work"
        (root / "bin").mkdir()
        (root / "bin" / "gh").write_text(GH)
        (root / "bin" / "gh").chmod(0o755)
        self._run("git", "init", "-q", "--bare", "-b", "main", str(self.origin), cwd=root)
        self._run("git", "clone", "-q", str(self.origin), str(self.work), cwd=root)
        for name in (*FILES, "scripts/release.py", ".github/workflows/release.yml"):
            (self.work / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO / name, self.work / name)
        self.base = release.project_version(self.work)
        self.commit("base")
        self.git("tag", f"v{self.base}")
        self.git("push", "-q", "origin", f"v{self.base}")
        (root / "released").touch()

    def _run(self, *cmd: str, cwd: Path) -> str:
        env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"}
        done = subprocess.run(  # noqa: S603
            cmd, cwd=cwd, env=env, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def git(self, *args: str) -> str:
        return self._run("git", "-c", "user.name=t", "-c", "user.email=t@e.test", *args,
                         cwd=self.work)  # fmt: skip

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        self.git("push", "-q", "origin", "HEAD:main")
        return self.git("rev-parse", "HEAD")

    def release(self) -> tuple[str, str]:
        """Merge a release pull request. Returns (its tag, its commit)."""
        _unreleased(self.work, "### Fixed\n\n- A thing.")
        _, new = release.bump("patch", self.work, DAY)
        (self.root / "released").unlink()
        return f"v{new}", self.commit(f"Release {new}")

    def tag(self, tested: str) -> subprocess.CompletedProcess:
        (self.root / "calls").write_text("")
        env = {
            **os.environ,
            "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
            "FAKE": str(self.root),
            "GITHUB_REPOSITORY": "parthit/botrbac",
        }
        return subprocess.run(  # noqa: S603
            [str(REPO / "scripts" / "tag-release"), tested],
            cwd=self.work, env=env, capture_output=True, text=True,
        )  # fmt: skip

    def started(self) -> list[str]:
        calls = (self.root / "calls").read_text().splitlines()
        return [c.rsplit("ref=", 1)[1] for c in calls if "dispatches" in c]

    def tags(self) -> dict[str, str]:
        out = self._run("git", "-C", str(self.origin), "tag",
                        "--format=%(refname:short) %(objectname)", cwd=self.root)  # fmt: skip
        return dict(line.split() for line in out.splitlines())


@pytest.fixture
def repo(tmp_path) -> Repo:
    return Repo(tmp_path)


def test_a_merged_release_is_tagged_and_started_once(repo) -> None:
    tag, commit = repo.release()
    done = repo.tag(commit)
    assert done.returncode == 0, done.stderr
    assert repo.tags()[tag] == commit and repo.started() == [tag]
    (repo.root / "runs").write_text("1")
    assert repo.tag(commit).returncode == 0 and repo.started() == []


def test_the_tag_goes_on_the_release_not_on_what_was_merged_after_it(repo) -> None:
    """The release's own CI run can be cancelled by the next merge's."""
    tag, commit = repo.release()
    (repo.work / "README.md").write_text("later\n")
    later = repo.commit("Something else")
    assert repo.tag(later).returncode == 0
    assert repo.tags()[tag] == commit != later and repo.started() == [tag]


def test_any_other_merge_starts_nothing(repo) -> None:
    before = repo.tags()
    done = repo.tag(repo.commit("Something else"))
    assert done.returncode == 0 and "released already" in done.stdout
    assert repo.started() == [] and repo.tags() == before


def test_a_release_that_could_not_be_started_is_started_by_running_it_again(repo) -> None:
    tag, commit = repo.release()
    (repo.root / "down").touch()
    assert repo.tag(commit).returncode != 0
    (repo.root / "down").unlink()
    assert repo.tag(commit).returncode == 0 and repo.started() == [tag]


def test_a_version_whose_files_disagree_is_not_tagged(repo) -> None:
    pyproject = repo.work / "pyproject.toml"
    pyproject.write_text(pyproject.read_text().replace(f'"{repo.base}"', '"9.9.9"'))
    done = repo.tag(repo.commit("Only half a release"))
    assert done.returncode != 0 and "the tag says 9.9.9" in done.stderr
    assert "v9.9.9" not in repo.tags() and repo.started() == []


def test_a_release_from_before_the_script_is_left_to_a_person(repo) -> None:
    workflow = repo.work / ".github" / "workflows" / "release.yml"
    workflow.write_text(workflow.read_text().replace("  workflow_dispatch:\n", ""))
    tag, commit = repo.release()
    done = repo.tag(commit)
    assert done.returncode == 0 and "Tag it by hand" in done.stdout
    assert tag not in repo.tags() and repo.started() == []


def test_a_commit_that_is_not_on_main_is_refused(repo) -> None:
    repo.release()
    repo.git("switch", "-q", "-c", "other")
    repo.git("commit", "-q", "--allow-empty", "-m", "not merged")
    assert repo.tag(repo.git("rev-parse", "HEAD")).returncode != 0
    assert repo.started() == []


# ---- the workflow ----------------------------------------------------------------------


def test_only_a_passing_push_to_our_main_can_tag() -> None:
    text = (WORKFLOWS / "tag-release.yml").read_text()
    assert (
        "\n  workflow_run:\n    workflows: [CI]\n    types: [completed]\n    branches: [main]\n"
        in text
    )
    assert (WORKFLOWS / "ci.yml").read_text().startswith("name: CI\n")
    for guard in (
        "workflow_run.conclusion == 'success'",
        "workflow_run.event == 'push'",
        "workflow_run.head_repository.full_name == github.repository",
    ):
        assert guard in text
    # It runs main's own script, never the code of the run that started it.
    assert "ref: main\n" in text and text.count("head_sha") == 1
    assert re.findall(r"^      ([a-z-]+): write", text, re.M) == ["contents", "actions"]
