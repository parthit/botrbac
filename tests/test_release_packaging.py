"""Releases: the distribution's name and version, the installer's PyPI and git paths, moving
an install off the old package name, and the workflows that publish (docs/releasing.md)."""

import re
import stat
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest

import botrbac_cli
from botrbac_cli.protect import refusal
from scoped_drive_mcp.config import DEFAULT_SOURCE_REPO
from scoped_drive_mcp.terminal.feature import (
    install_script,
    install_source,
    pypi_requirement,
    setup_markdown,
)
from tests.conftest import BASE_URL

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"
FORK = "https://github.com/acme/botrbac-fork"
SHA = "0123456789abcdef0123456789abcdef01234567"
TAG = "v0.2.0"
PYPI = "botrbac==0.2.0"
GIT = f"git+{DEFAULT_SOURCE_REPO}@{TAG}"

sys.path.insert(0, str(REPO / "scripts"))
import release  # noqa: E402 - scripts/release.py, what the release workflow runs

# ---- name and version ------------------------------------------------------------------


def _project() -> dict:
    return tomllib.loads((REPO / "pyproject.toml").read_text())["project"]


def test_the_distribution_is_named_botrbac_and_the_command_too() -> None:
    project = _project()
    assert project["name"] == "botrbac"
    assert project["scripts"] == {"botrbac": "botrbac_cli.main:main"}
    lock = tomllib.loads((REPO / "uv.lock").read_text())
    names = {package["name"] for package in lock["package"]}
    assert "botrbac" in names and "scoped-drive-mcp" not in names
    assert "scoped-drive-mcp" not in (REPO / "requirements.txt").read_text()


def test_the_version_is_the_same_everywhere_it_lives() -> None:
    version = _project()["version"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)
    assert botrbac_cli.__version__ == version
    assert release.locked_version() == version
    # The newest release in the changelog is this version, unless work on the next has begun.
    changelog = (REPO / "CHANGELOG.md").read_text()
    released = re.findall(r"^## \[(\d+\.\d+\.\d+)\] - \d{4}-\d{2}-\d{2}$", changelog, re.MULTILINE)
    assert released and released[0] == version, "see docs/releasing.md, step 2 and 3"
    assert release.problems(f"v{version}") == []


def test_every_changelog_version_has_its_link() -> None:
    changelog = (REPO / "CHANGELOG.md").read_text()
    headings = re.findall(r"^## \[([^\]]+)\]", changelog, re.MULTILINE)
    assert headings[0] == "Unreleased"
    links = dict(re.findall(r"^\[([^\]]+)\]: (\S+)$", changelog, re.MULTILINE))
    assert list(links) == headings
    newest = headings[1]
    assert links["Unreleased"].endswith(f"/compare/v{newest}...main")
    for newer, older in zip(headings[1:], headings[2:], strict=False):
        assert links[newer].endswith(f"/compare/v{older}...v{newer}")


def test_release_check_names_what_disagrees(tmp_path) -> None:
    for name in ("pyproject.toml", "uv.lock", "CHANGELOG.md"):
        (tmp_path / name).write_text((REPO / name).read_text())
    cli = tmp_path / "src" / "botrbac_cli"
    cli.mkdir(parents=True)
    (cli / "__init__.py").write_text('__version__ = "9.9.9"\n')
    version = _project()["version"]
    assert release.problems(f"v{version}", tmp_path) == [
        f"src/botrbac_cli/__init__.py (__version__) says 9.9.9, the tag says {version}"
    ]
    wrong = release.problems("v9.9.9", tmp_path)
    assert len(wrong) == 4 and any("CHANGELOG.md has no `## [9.9.9]" in line for line in wrong)
    for tag in ("0.2.0", "v0.2", "v0.2.0rc1", "release", "v1.2.3; id"):
        assert release.problems(tag, tmp_path) == [
            f"the tag is {tag!r}; a release tag looks like v1.2.3"
        ]


def test_release_notes_are_one_version_s_section() -> None:
    date, notes = release.changelog_section("0.1.0")
    assert date == "2026-11-30"
    assert notes.startswith("The state of `main` before releases were tracked.")
    assert "## [" not in notes and "]: https://" not in notes
    date, notes = release.changelog_section("0.2.0")
    assert date == "2026-12-08" and notes.startswith("### Highlights")
    assert "## [0.1.0]" not in notes and "MCP server with an allowlist" not in notes
    assert release.changelog_section("7.7.7") == ("", "")
    assert release.main(["notes", "7.7.7"]) == 1


def _wheel(path: Path, extra: dict[str, str] | None = None, skip: str = "") -> Path:
    info = "botrbac-0.2.0.dist-info"
    files = dict.fromkeys(release.WHEEL_NEEDS, "")
    files[f"{info}/licenses/LICENSE"] = "MIT"
    files[f"{info}/entry_points.txt"] = "[console_scripts]\nbotrbac = botrbac_cli.main:main\n"
    files.update(extra or {})
    files.pop(skip, None)
    with zipfile.ZipFile(path, "w") as wheel:
        for name, text in files.items():
            wheel.writestr(name, text)
    return path


def test_the_wheel_check_refuses_what_should_not_ship(tmp_path) -> None:
    name = "botrbac-0.2.0-py3-none-any.whl"
    assert release.wheel_problems(_wheel(tmp_path / name), "0.2.0") == []
    for extra, said in (
        ({"tests/test_x.py": ""}, "unexpected file: tests/test_x.py"),
        (
            {"scoped_drive_mcp/tests/test_x.py": ""},
            "must not ship: scoped_drive_mcp/tests/test_x.py",
        ),
        ({"scoped_drive_mcp/.env": "X=1"}, "must not ship: scoped_drive_mcp/.env"),
        ({"botrbac_cli/credentials.json": "{}"}, "must not ship: botrbac_cli/credentials.json"),
        ({"botrbac_cli/id.pem": ""}, "must not ship: botrbac_cli/id.pem"),
    ):
        assert said in release.wheel_problems(_wheel(tmp_path / name, extra), "0.2.0")
    for missing in (
        "scoped_drive_mcp/templates/terminal_install.sh",
        "botrbac-0.2.0.dist-info/licenses/LICENSE",
    ):
        found = release.wheel_problems(_wheel(tmp_path / name, skip=missing), "0.2.0")
        assert found == [f"missing: {missing}"]
    no_command = _wheel(tmp_path / name, {"botrbac-0.2.0.dist-info/entry_points.txt": ""})
    assert "entry point" in release.wheel_problems(no_command, "0.2.0")[0]
    old_name = _wheel(tmp_path / "scoped_drive_mcp-0.2.0-py3-none-any.whl")
    assert "not botrbac-0.2.0-py3-none-any.whl" in release.wheel_problems(old_name, "0.2.0")[0]


# ---- PyPI first, git as the fallback ---------------------------------------------------


def test_only_a_release_tag_of_the_upstream_repository_names_a_pypi_version() -> None:
    assert pypi_requirement(None, TAG) == PYPI
    assert pypi_requirement(DEFAULT_SOURCE_REPO, "v12.0.3") == "botrbac==12.0.3"
    # A fork does not publish under this name; a commit or a branch is no release.
    assert pypi_requirement(FORK, TAG) == ""
    for ref in (None, "", SHA, "main", "0.2.0", "v0.2", "v0.2.0rc1", "release/0.2.0", "v0.2.0-fix"):
        assert pypi_requirement(None, ref) == "", ref
    # Never something a shell would read: the ref has passed clean_install_ref first.
    for ref in ("v0.2.0; id", "v0.2.0$(id)", "v0.2.0'", "v0.2.0\n"):
        assert pypi_requirement(None, ref) in ("", PYPI) and "id" not in pypi_requirement(None, ref)
    # The git form is what it was.
    assert install_source(None, TAG) == GIT


def test_the_script_carries_the_pypi_version_only_when_there_is_one() -> None:
    assert f"PYPI='{PYPI}'" in install_script(BASE_URL, None, TAG)
    assert f"SOURCE='{GIT}'" in install_script(BASE_URL, None, TAG)
    for script in (
        install_script(BASE_URL),
        install_script(BASE_URL, None, SHA),
        install_script(BASE_URL, FORK, TAG),
    ):
        assert "PYPI=''" in script and "{{" not in script
    for script in (install_script(BASE_URL, None, TAG), install_script(BASE_URL, FORK, SHA)):
        result = subprocess.run(  # noqa: S603 - the script this repo serves
            ["/bin/sh", "-n"], input=script, text=True, capture_output=True
        )
        assert result.returncode == 0, result.stderr


# Stand-ins for uv, pipx, claude and botrbac that record how they were called. `uv` and
# `pipx` fail any install whose words match $STUB_FAIL, and list $STUB_TOOLS as installed.
_INSTALLER = """#!/bin/sh
echo "{name} $*" >> "$STUB_LOG"
case "$*" in
  "tool list"|"list --short") [ -z "${{STUB_TOOLS:-}}" ] || echo "$STUB_TOOLS" ;;
  *install*) [ -z "${{STUB_FAIL:-}}" ] || case "$*" in *"$STUB_FAIL"*) exit 1 ;; esac ;;
esac
exit 0
"""
_OTHER = '#!/bin/sh\necho "{name} $*" >> "$STUB_LOG"\n{body}\nexit 0\n'


def _run(
    tmp_path: Path, script: str, tools: tuple[str, ...] = ("uv",), **env: str
) -> tuple[subprocess.CompletedProcess, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stubs = {name: _INSTALLER.format(name=name) for name in tools}
    stubs["claude"] = _OTHER.format(name="claude", body="")
    status = f'[ "$1" = status ] && echo "Server:   {BASE_URL}"'
    stubs["botrbac"] = _OTHER.format(name="botrbac", body=status)
    for name, text in stubs.items():
        path = bin_dir / name
        path.write_text(text)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    home = tmp_path / "home"
    home.mkdir()
    log = tmp_path / "calls.log"
    log.touch()
    full_env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(home),
        "STUB_LOG": str(log),
        **env,
    }
    result = subprocess.run(  # noqa: S603 - the script this repo serves
        ["/bin/sh", "-s", "--"],
        input=script,
        text=True,
        capture_output=True,
        env=full_env,
        timeout=30,
    )
    calls = [c for c in log.read_text().splitlines() if c.startswith(tools)]
    return result, calls


def test_a_release_is_installed_from_pypi_when_pypi_has_it(tmp_path) -> None:
    result, calls = _run(tmp_path, install_script(BASE_URL, None, TAG))
    assert result.returncode == 0, result.stderr + result.stdout
    assert calls == ["uv tool list", f"uv tool install --upgrade {PYPI}"]
    assert f"from PyPI ({PYPI})" in result.stdout and f"Version: {TAG}" in result.stdout
    assert "could not be reached" not in result.stdout


def test_a_release_pypi_does_not_have_is_installed_from_its_git_tag(tmp_path) -> None:
    """Today's case: the tag exists and the PyPI release does not (yet)."""
    result, calls = _run(tmp_path, install_script(BASE_URL, None, TAG), STUB_FAIL="botrbac==")
    assert result.returncode == 0, result.stderr + result.stdout
    assert calls == [
        "uv tool list",
        f"uv tool install --upgrade {PYPI}",
        f"uv tool install --upgrade {GIT}",
    ]
    assert f"PyPI does not have {PYPI} (or could not be reached)" in result.stdout
    assert "botrbac doctor" in (tmp_path / "calls.log").read_text()  # and the setup went on


def test_pipx_takes_the_same_two_paths(tmp_path) -> None:
    script = install_script(BASE_URL, None, TAG)
    one = tmp_path / "one"
    one.mkdir()
    result, calls = _run(one, script, tools=("pipx",))
    assert result.returncode == 0, result.stderr + result.stdout
    assert calls == ["pipx list --short", f"pipx install --force {PYPI}"]
    two = tmp_path / "two"
    two.mkdir()
    result, calls = _run(two, script, tools=("pipx",), STUB_FAIL="botrbac==")
    assert result.returncode == 0, result.stderr + result.stdout
    assert calls[1:] == [f"pipx install --force {PYPI}", f"pipx install --force {GIT}"]


def test_an_install_that_fails_both_ways_stops_before_anything_else(tmp_path) -> None:
    result, calls = _run(tmp_path, install_script(BASE_URL, None, TAG), STUB_FAIL="install")
    assert result.returncode == 1 and "uv could not install botrbac" in result.stderr
    assert len(calls) == 3
    assert "botrbac" not in (tmp_path / "calls.log").read_text().replace(PYPI, "").replace(GIT, "")


@pytest.mark.parametrize(
    ("repo", "ref", "source"),
    [(None, SHA, f"git+{DEFAULT_SOURCE_REPO}@{SHA}"), (FORK, TAG, f"git+{FORK}@{TAG}")],
)
def test_a_commit_or_a_fork_never_goes_through_pypi(tmp_path, repo, ref, source) -> None:
    result, calls = _run(tmp_path, install_script(BASE_URL, repo, ref))
    assert result.returncode == 0, result.stderr + result.stdout
    assert calls == ["uv tool list", f"uv tool install --upgrade {source}"]
    assert "PyPI" not in result.stdout


# ---- an install under the old package name ---------------------------------------------

OLD = "scoped-drive-mcp v0.1.0"


def test_an_old_install_is_replaced_first_and_removed_only_after(tmp_path) -> None:
    script = install_script(BASE_URL, None, SHA)
    source = f"git+{DEFAULT_SOURCE_REPO}@{SHA}"
    result, calls = _run(tmp_path, script, STUB_TOOLS=f"ruff v0.9.0\n- ruff\n{OLD}\n- botrbac")
    assert result.returncode == 0, result.stderr + result.stdout
    assert calls == [
        "uv tool list",
        # Over the old package's `botrbac` command, which a plain install refuses to touch.
        f"uv tool install --upgrade --force {source}",
        "uv tool uninstall scoped-drive-mcp",
        # uv took the command out with the old package: link it again.
        f"uv tool install --upgrade {source}",
    ]
    assert "old package name (scoped-drive-mcp)" in result.stdout


def test_an_old_install_stays_when_the_new_one_cannot_be_installed(tmp_path) -> None:
    script = install_script(BASE_URL, None, TAG)
    result, calls = _run(tmp_path, script, STUB_TOOLS=OLD, STUB_FAIL="install")
    assert result.returncode == 1
    assert not any("uninstall" in call for call in calls), calls


def test_an_old_install_moves_to_the_pypi_release_or_its_tag(tmp_path) -> None:
    script = install_script(BASE_URL, None, TAG)
    one = tmp_path / "one"
    one.mkdir()
    result, calls = _run(one, script, STUB_TOOLS=OLD)
    assert result.returncode == 0, result.stderr + result.stdout
    assert calls[1:] == [
        f"uv tool install --upgrade --force {PYPI}",
        "uv tool uninstall scoped-drive-mcp",
        f"uv tool install --upgrade {PYPI}",
    ]
    two = tmp_path / "two"
    two.mkdir()
    result, calls = _run(two, script, STUB_TOOLS=OLD, STUB_FAIL="botrbac==")
    assert result.returncode == 0, result.stderr + result.stdout
    # Linked again from what was really installed, not from PyPI.
    assert calls[1:] == [
        f"uv tool install --upgrade --force {PYPI}",
        f"uv tool install --upgrade --force {GIT}",
        "uv tool uninstall scoped-drive-mcp",
        f"uv tool install --upgrade {GIT}",
    ]


def test_pipx_moves_an_old_install_too(tmp_path) -> None:
    script = install_script(BASE_URL, None, SHA)
    result, calls = _run(tmp_path, script, tools=("pipx",), STUB_TOOLS="scoped-drive-mcp 0.1.0")
    assert result.returncode == 0, result.stderr + result.stdout
    assert calls == [
        "pipx list --short",
        f"pipx install --force git+{DEFAULT_SOURCE_REPO}@{SHA}",
        "pipx uninstall scoped-drive-mcp",
    ]


def test_a_tool_that_only_mentions_the_old_name_is_not_an_old_install(tmp_path) -> None:
    listed = "botrbac v0.2.0\n- botrbac\nnot-scoped-drive-mcp v1.0.0\nscoped-drive-mcp-extras v1"
    result, calls = _run(tmp_path, install_script(BASE_URL, None, SHA), STUB_TOOLS=listed)
    assert result.returncode == 0, result.stderr + result.stdout
    assert not any("uninstall" in call or "--force" in call for call in calls), calls


@pytest.mark.parametrize(
    "command",
    [
        # The new name, every way the docs and the installer spell it.
        "uv tool uninstall botrbac",
        "pipx uninstall botrbac",
        "uv tool uninstall scoped-drive-mcp && uv tool install botrbac",
        "pipx uninstall scoped-drive-mcp && pipx install botrbac",
        "pip uninstall -y botrbac==0.2.0",
        # The old name still names a real install on computers set up before 0.2.0.
        "uv tool uninstall scoped-drive-mcp",
        "pipx uninstall scoped-drive-mcp",
        "pip uninstall scoped_drive_mcp",
        "python3 -m pip uninstall -y scoped.drive.mcp",
    ],
)
def test_an_agent_cannot_uninstall_botrbac_under_either_name(command) -> None:
    why = refusal("Bash", {"command": command})
    assert why and "uninstall botrbac" in why


@pytest.mark.parametrize(
    "command",
    [
        "uv tool install botrbac",
        "uv tool install --upgrade botrbac==0.2.0",
        "pipx install --force botrbac",
        f"uv tool install --upgrade {GIT}",
    ],
)
def test_installing_or_upgrading_botrbac_is_not_refused(command) -> None:
    assert refusal("Bash", {"command": command}) is None


# ---- the guides ------------------------------------------------------------------------


def test_the_agent_guide_installs_from_pypi_where_it_can_with_git_as_the_way_on() -> None:
    guide = setup_markdown(BASE_URL, None, TAG)
    assert f"uv tool install {PYPI}" in guide and f"pipx install {PYPI}" in guide
    assert f"`uv tool install {GIT}` (or `pipx install {GIT}`)" in guide
    assert "(`==0.2.0` is the version this site runs" in guide
    # No version named: the newest release, or the repository.
    plain = setup_markdown(BASE_URL)
    assert "uv tool install botrbac\n" in plain and "pipx install botrbac\n" in plain
    assert f"`uv tool install git+{DEFAULT_SOURCE_REPO}`" in plain
    # A commit or a fork: git only, as before.
    for guide in (setup_markdown(BASE_URL, None, SHA), setup_markdown(BASE_URL, FORK, TAG)):
        assert "PyPI" not in guide and "uv tool install git+" in guide
    for guide in (plain, setup_markdown(BASE_URL, FORK, SHA)):
        assert "{{" not in guide
        assert "uv tool uninstall scoped-drive-mcp" in guide and "themselves" in guide


def test_the_docs_name_the_package_botrbac() -> None:
    terminal = (REPO / "docs" / "terminal.md").read_text()
    assert "`uv tool install botrbac` (or `pipx install botrbac`)" in terminal
    assert "uv tool install git+https://github.com/parthit/botrbac@<commit>" in terminal
    assert "Remove the program: `uv tool uninstall botrbac`" in terminal
    assert "`uv tool uninstall scoped-drive-mcp && uv tool install botrbac`" in terminal
    for path in ("docs/terminal.md", "docs/terminal-agent-setup.md", "CONTRIBUTING.md"):
        assert "the package is named `scoped-drive-mcp`" not in (REPO / path).read_text(), path


# ---- the workflows ---------------------------------------------------------------------

_USES = re.compile(r"^\s*(?:- )?uses: (\S+)(.*)$", re.MULTILINE)


def test_every_action_is_pinned_to_a_full_commit_with_its_version() -> None:
    seen: dict[str, set[str]] = {}
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for action, rest in _USES.findall(path.read_text()):
            if action.startswith("./"):
                continue  # this repository's own workflow, at the same commit
            name, _, ref = action.partition("@")
            assert re.fullmatch(r"[0-9a-f]{40}", ref), f"{path.name}: pin {action} to a commit"
            assert re.fullmatch(r" # v\d+(\.\d+){0,2}", rest), (
                f"{path.name}: {action} needs its version in a comment"
            )
            seen.setdefault("/".join(name.split("/")[:2]), set()).add(ref)
    # One commit per action across the workflows, so Dependabot moves them together.
    assert {name: refs for name, refs in seen.items() if len(refs) > 1} == {}


def test_every_checkout_drops_its_credentials() -> None:
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = path.read_text()
        assert text.count("actions/checkout@") == text.count("persist-credentials: false"), (
            path.name
        )


@pytest.mark.parametrize("name", ["release.yml", "codeql.yml", "scorecard.yml"])
def test_new_workflows_grant_nothing_to_write_at_the_top(name) -> None:
    text = (WORKFLOWS / name).read_text()
    top = re.search(r"^permissions: (.*)$", text, re.MULTILINE)
    assert top and top.group(1) in ("{}", "read-all"), name
    assert "secrets." not in text, f"{name} must not use stored secrets"
    assert "pull_request_target" not in text


def test_the_release_workflow_publishes_only_a_checked_tag_without_a_token() -> None:
    text = (WORKFLOWS / "release.yml").read_text()
    assert re.search(r'^on:\n  push:\n    tags: \["v\*"\]\n\n', text, re.MULTILINE)
    jobs = dict(re.findall(r"^  ([a-z-]+):\n((?:    .*\n|\n)+)", text.split("\njobs:\n")[1], re.M))
    assert list(jobs) == ["verify", "checks", "build", "provenance", "publish", "github-release"]
    assert 'scripts/release.py check "$GITHUB_REF_NAME"' in jobs["verify"]
    assert "uses: ./.github/workflows/ci.yml" in jobs["checks"]
    assert "workflow_call:" in (WORKFLOWS / "ci.yml").read_text()
    for step in ("uv build", "twine==", "scripts/release.py wheel", "botrbac --version"):
        assert step in jobs["build"], step
    # Nothing is published unless the checks and the build both passed.
    assert "needs: [checks, build]" in jobs["provenance"]
    assert "actions/attest-build-provenance@" in jobs["provenance"]
    assert "needs: [verify, provenance]" in jobs["publish"]
    assert "pypa/gh-action-pypi-publish@" in jobs["publish"]
    assert "name: pypi\n" in jobs["publish"] and "password" not in text and "TOKEN }}" not in text
    assert "needs: [verify, publish]" in jobs["github-release"]
    assert "scripts/release.py notes" in jobs["github-release"]
    # Who may do what: OIDC only where something is signed or published, write only to release.
    writes = {
        name: sorted(re.findall(r"^      ([a-z-]+): write$", body, re.M))
        for name, body in jobs.items()
    }
    assert writes == {
        "verify": [],
        "checks": [],
        "build": [],
        "provenance": ["attestations", "id-token"],
        "publish": ["id-token"],
        "github-release": ["contents"],
    }


def test_the_runbook_names_the_real_check_names_and_publisher() -> None:
    runbook = (REPO / "docs" / "releasing.md").read_text()
    ci = (WORKFLOWS / "ci.yml").read_text()
    required = re.findall(r'\{"context": "([^"]+)"\}', runbook)
    assert required[:2] == ["Lint and test", "Dependency audit"]
    for name in required[:2]:
        assert f"    name: {name}\n" in ci, (
            f"ci.yml has no job named {name!r}; fix docs/releasing.md"
        )
    codeql = (WORKFLOWS / "codeql.yml").read_text()
    assert "name: Analyze (${{ matrix.language }})" in codeql
    languages = re.search(r"language: \[(.+)\]", codeql)
    assert languages
    assert required[2:] == [f"Analyze ({lang})" for lang in languages.group(1).split(", ")]
    for value in ("| PyPI Project Name | `botrbac` |", "| Workflow name | `release.yml` |"):
        assert value in runbook
    assert "| Environment name | `pypi` |" in runbook
    assert (REPO / ".github" / "CODEOWNERS").read_text().strip().endswith("@parthit")
