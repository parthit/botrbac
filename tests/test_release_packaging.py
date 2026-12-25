"""Releases: the distribution's name and version, the installer's PyPI and git paths, moving
an install off the old package name, and the workflows that publish
(docs/maintainers/releasing.md)."""

import json
import os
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
from scoped_drive_mcp.config import DEFAULT_SOURCE_REPO, Settings
from scoped_drive_mcp.terminal.feature import (
    install_script,
    install_source,
    pypi_requirement,
    setup_markdown,
)
from tests import dash
from tests.conftest import BASE_URL, make_settings
from tests.terminal_helpers import terminal_app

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
    assert released and released[0] == version, "see docs/maintainers/releasing.md, step 1"
    assert release.problems(f"v{version}") == []


def test_the_mcp_registry_entry_matches_the_release() -> None:
    """server.json is what the official MCP Registry lists; publish it with each release."""
    entry = json.loads((REPO / "server.json").read_text())
    assert entry["version"] == _project()["version"], "docs/maintainers/releasing.md, step 1"
    assert entry["name"] == "io.github.parthit/botrbac"
    assert len(entry["description"]) <= 100  # the registry's limit
    assert entry["remotes"] == [{"type": "streamable-http", "url": "https://botrbac.com/mcp"}]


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
    for name in ("pyproject.toml", "uv.lock", "CHANGELOG.md", "server.json"):
        (tmp_path / name).write_text((REPO / name).read_text())
    cli = tmp_path / "src" / "botrbac_cli"
    cli.mkdir(parents=True)
    (cli / "__init__.py").write_text('__version__ = "9.9.9"\n')
    version = _project()["version"]
    assert release.problems(f"v{version}", tmp_path) == [
        f"src/botrbac_cli/__init__.py (__version__) says 9.9.9, the tag says {version}"
    ]
    wrong = release.problems("v9.9.9", tmp_path)
    assert len(wrong) == 5 and any("CHANGELOG.md has no `## [9.9.9]" in line for line in wrong)
    assert f"server.json (the MCP Registry entry) says {version}, the tag says 9.9.9" in wrong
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


_METADATA = """\
Metadata-Version: 2.4
Name: botrbac
Version: 0.2.0
Requires-Python: >=3.12
Requires-Dist: cryptography>=50.0.2
Requires-Dist: httpx>=0.27
Requires-Dist: mcp<2,>=1.30
Provides-Extra: server
Requires-Dist: psycopg[binary]<4,>=3.2; extra == 'server'
Requires-Dist: uvicorn>=0.32; extra == 'server'
Provides-Extra: vm
Requires-Dist: mfusepy<4,>=3.2; extra == 'vm'
Description-Content-Type: text/markdown

# Bot RBAC

[Terminal](https://github.com/parthit/botrbac/blob/v0.2.0/docs/terminal.md), [below](#install)

## Install

    pip install "botrbac[server]"
"""


def _wheel(path: Path, extra: dict[str, str] | None = None, skip: str = "") -> Path:
    info = "botrbac-0.2.0.dist-info"
    files = dict.fromkeys(release.WHEEL_NEEDS, "")
    files[f"{info}/METADATA"] = _METADATA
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


def test_the_wheel_check_reads_what_an_install_pulls_in_and_what_pypi_shows(tmp_path) -> None:
    name, info = "botrbac-0.2.0-py3-none-any.whl", "botrbac-0.2.0.dist-info/METADATA"

    def problems(old: str, new: str) -> list[str]:
        assert old in _METADATA
        return release.wheel_problems(
            _wheel(tmp_path / name, {info: _METADATA.replace(old, new)}), "0.2.0"
        )

    # A server package among the plain requirements: every `pip install botrbac` gets it.
    (found,) = problems("Requires-Dist: uvicorn>=0.32; extra == 'server'", "Requires-Dist: pypdf")
    assert "would install ['cryptography', 'httpx', 'mcp', 'pypdf']" in found
    (found,) = problems("Provides-Extra: vm\n", "")
    assert found == "the extras are ['server'], not ['server', 'vm']"
    assert problems(">=3.12\n", ">=3.12,<3.13\n") == ["Requires-Python is not >=3.12"]
    assert problems("## Install", "## Setup") == [
        "the description has no Install section (hatch_build.py)"
    ]
    (found,) = problems("[below](#install)", "[docs](docs/terminal.md) [below](#install)")
    assert found.endswith("only works in the repository: ](docs/terminal.md)")
    (found,) = problems("# Bot RBAC\n", '# Bot RBAC\n<img src="docs/images/files.png">\n')
    assert 'only works in the repository: src="' in found
    assert release.wheel_problems(_wheel(tmp_path / name, skip=info), "0.2.0") == [
        f"missing: {info}"
    ]


# ---- PyPI is strictly opt-in -----------------------------------------------------------
#
# Until the project's own release is on PyPI, the name `botrbac` there is whoever
# registers it. So the default (TERMINAL_INSTALL_FROM_PYPI unset) must behave exactly as
# before PyPI was thought of: git, at the site's version, and no document says otherwise.


def test_the_flag_is_off_by_default_and_read_from_the_environment(monkeypatch) -> None:
    assert Settings.model_fields["terminal_install_from_pypi"].default is False
    assert make_settings().terminal_install_from_pypi is False
    monkeypatch.setenv("TERMINAL_INSTALL_FROM_PYPI", "true")
    assert Settings().terminal_install_from_pypi is True
    for path in (
        ".env.example",
        "docs/settings.md",
        "docs/maintainers/releasing.md",
        "docs/terminal-reference.md",
    ):
        assert "TERMINAL_INSTALL_FROM_PYPI" in (REPO / path).read_text(), path


def test_without_the_flag_nothing_names_pypi() -> None:
    for repo, ref in ((None, None), (None, TAG), (None, SHA), (FORK, TAG), (FORK, SHA)):
        assert pypi_requirement(repo, ref) == ""
        script = install_script(BASE_URL, repo, ref)
        assert "PYPI=''" in script and "'botrbac==" not in script and "{{" not in script
        guide = setup_markdown(BASE_URL, repo, ref)
        source = install_source(repo, ref)
        assert f"uv --version && uv tool install {source}\n" in guide
        assert f"pipx --version && pipx install {source}\n" in guide
        assert f"`uv tool install --upgrade {source}` (or `pipx install --force {source}`)" in guide
        assert "PyPI" not in guide and "botrbac==" not in guide and "{{" not in guide
        assert not _BARE_PYPI.search(guide)
    assert "(`@v0.2.0` is the version this site runs" in setup_markdown(BASE_URL, None, TAG)


def test_with_the_flag_only_a_release_tag_of_the_upstream_repository_names_pypi() -> None:
    assert pypi_requirement(None, TAG, True) == PYPI
    assert pypi_requirement(DEFAULT_SOURCE_REPO, "v12.0.3", True) == "botrbac==12.0.3"
    # A fork does not publish under this name; a commit or a branch is no release; and
    # with no version named there is nothing exact to ask PyPI for.
    assert pypi_requirement(FORK, TAG, True) == ""
    for ref in (None, "", SHA, "main", "0.2.0", "v0.2", "v0.2.0rc1", "release/0.2.0", "v0.2.0-fix"):
        assert pypi_requirement(None, ref, True) == "", ref
    # Never something a shell would read: the ref has passed clean_install_ref first.
    for ref in ("v0.2.0; id", "v0.2.0$(id)", "v0.2.0'", "v0.2.0\n"):
        assert "id" not in pypi_requirement(None, ref, True)
    # The git form is what it was.
    assert install_source(None, TAG) == GIT


def test_with_the_flag_the_script_carries_the_pypi_version_only_when_there_is_one() -> None:
    assert f"PYPI='{PYPI}'" in install_script(BASE_URL, None, TAG, True)
    assert f"SOURCE='{GIT}'" in install_script(BASE_URL, None, TAG, True)
    for script in (
        install_script(BASE_URL, from_pypi=True),
        install_script(BASE_URL, None, SHA, True),
        install_script(BASE_URL, FORK, TAG, True),
    ):
        assert "PYPI=''" in script and "{{" not in script
    for script in (install_script(BASE_URL, None, TAG, True), install_script(BASE_URL, FORK, SHA)):
        result = subprocess.run(  # noqa: S603 - the script this repo serves
            ["/bin/sh", "-n"], input=script, text=True, capture_output=True
        )
        assert result.returncode == 0, result.stderr


def test_the_site_serves_pypi_only_when_its_setting_says_so(world, memstore, oauth) -> None:
    off = dash.client(terminal_app(world, memstore, oauth, terminal_install_ref=TAG))
    script, guide = off.get("/terminal/install.sh").text, off.get("/terminal/setup.md").text
    assert "PYPI=''" in script and f"SOURCE='{GIT}'" in script
    assert f"uv tool install {GIT}" in guide and "PyPI" not in guide
    on = dash.client(
        terminal_app(
            world, memstore, oauth, terminal_install_ref=TAG, terminal_install_from_pypi=True
        )
    )
    script, guide = on.get("/terminal/install.sh").text, on.get("/terminal/setup.md").text
    assert f"PYPI='{PYPI}'" in script and f"SOURCE='{GIT}'" in script
    assert f"uv tool install {PYPI}" in guide and f"`uv tool install {GIT}`" in guide
    # The setting changes nothing for a site pinned to a commit, or one that names no version.
    for extra in ({"terminal_install_ref": SHA}, {}):
        c = dash.client(
            terminal_app(world, memstore, oauth, terminal_install_from_pypi=True, **extra)
        )
        assert "PYPI=''" in c.get("/terminal/install.sh").text
        assert "PyPI" not in c.get("/terminal/setup.md").text


# A line that tells someone to install the unpinned name from PyPI.
# The name may carry an extra and quotes (`"botrbac[server]"`); followed by `@ git+…` it is
# an install from the repository, which is what the docs give until the name is ours.
_BARE_PYPI = re.compile(
    r"(?:uv tool|pipx|pip3?|uvx)\s+install\s+(?:-\S+\s+)*[\"']?botrbac(?:\[[\w,-]+\])?"
    r"(?![\w=./@\[-]|\s*@)"
)


_PINNED_PYPI = re.compile(
    r"(?:uv tool|pipx|pip3?)\s+install\s+(?:-\S+\s+)*[\"']?botrbac(?:\[[\w,-]+\])?=="
)


def test_no_document_tells_anyone_to_install_from_pypi_while_the_flag_defaults_to_off() -> None:
    """docs/maintainers/releasing.md ("After the first release") says when this guard may change."""
    assert Settings.model_fields["terminal_install_from_pypi"].default is False
    assert _BARE_PYPI.search("then run `uv tool install botrbac`.")
    assert _BARE_PYPI.search("pipx install --force botrbac")
    assert not _BARE_PYPI.search("uv tool install botrbac==0.2.0")
    assert not _BARE_PYPI.search(f"uv tool install git+{DEFAULT_SOURCE_REPO}")
    assert _BARE_PYPI.search('pip install "botrbac[server]"')
    assert _BARE_PYPI.search("uv tool install botrbac[server]")
    assert _PINNED_PYPI.search('pipx install "botrbac[server]==0.3.0"')
    from_git = f'uv tool install --force "botrbac[server] @ git+{DEFAULT_SOURCE_REPO}@v0.3.0"'
    assert not _BARE_PYPI.search(from_git) and not _PINNED_PYPI.search(from_git)
    files = [REPO / "README.md", REPO / "llms.txt", REPO / "SECURITY.md", REPO / "CONTRIBUTING.md"]
    files += sorted((REPO / "docs").rglob("*.md"))
    files += sorted(
        p for p in (REPO / "src" / "scoped_drive_mcp" / "templates").rglob("*") if p.is_file()
    )
    found = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), 1):
            if _BARE_PYPI.search(line) or _PINNED_PYPI.search(line):
                found.append(f"{path.relative_to(REPO)}:{number}: {line.strip()[:90]}")
    # The runbook's own post-publish check, run by the maintainer who just published.
    found = [f for f in found if not (f.startswith("docs/maintainers/releasing.md") and "uvx" in f)]
    assert found == []
    readme = (REPO / "README.md").read_text()
    for badge in ("img.shields.io/pypi", "pypi.org/project", "codeql.yml/badge", "scorecard.dev"):
        assert badge not in readme, (
            f"{badge}: add it after its first green run (docs/maintainers/releasing.md)"
        )
    # 0.3.0 was the first release on PyPI, and its notes were written before it was there.
    assert "Nothing has been published yet" in release.changelog_section("0.3.0")[1]
    # This version's notes give no PyPI install either, while the flag is off.
    section = release.changelog_section(_project()["version"])[1]
    assert section
    assert not _BARE_PYPI.search(section) and "Published as" not in section


# ---- the script, run against stand-ins --------------------------------------------------

# uv and pipx as far as the script can tell, and as real uv behaves (checked by hand with
# uv 0.11.32, see docs/terminal.md): every call is recorded; `uv tool uninstall` deletes
# the botrbac command, whichever package it belonged to; an install puts it back; an
# install whose words match $STUB_FAIL fails, and with $STUB_OFFLINE so does every install
# after the uninstall (no network for the re-link). $STUB_TOOLS is what is listed.
_INSTALLER = """#!/bin/sh
echo "{name} $*" >> "$STUB_LOG"
bin=$(dirname "$0")
case "$*" in
  "tool dir --bin") echo "$bin" ;;
  "tool list"|"list --short") [ -z "${{STUB_TOOLS:-}}" ] || echo "$STUB_TOOLS" ;;
  "tool uninstall "*)
    rm -f "$bin/botrbac"
    [ -e "$bin/botrbac" ] || [ -L "$bin/botrbac" ] || echo gone >> "$STUB_LOG.absent"
    : > "$STUB_LOG.uninstalled" ;;
  *install*)
    [ -z "${{STUB_FAIL:-}}" ] || case "$*" in *"$STUB_FAIL"*) exit 1 ;; esac
    if [ -n "${{STUB_OFFLINE:-}}" ] && [ -e "$STUB_LOG.uninstalled" ]; then exit 2; fi
    [ -e "$bin/botrbac" ] || ln -s "$bin/botrbac.real" "$bin/botrbac" ;;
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
    # The command is a link into the package, as uv and pipx make it.
    stubs["botrbac.real"] = _OTHER.format(name="botrbac", body=status)
    for name, text in stubs.items():
        path = bin_dir / name
        path.write_text(text)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    (bin_dir / "botrbac").symlink_to(bin_dir / "botrbac.real")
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


def test_a_release_tag_is_installed_from_git_when_the_flag_is_off(tmp_path) -> None:
    result, calls = _run(tmp_path, install_script(BASE_URL, None, TAG))
    assert result.returncode == 0, result.stderr + result.stdout
    assert calls == ["uv tool list", f"uv tool install --upgrade {GIT}"]
    assert "PyPI" not in result.stdout and f"Version: {TAG}" in result.stdout


def test_a_release_is_installed_from_pypi_when_the_flag_is_on_and_pypi_has_it(tmp_path) -> None:
    result, calls = _run(tmp_path, install_script(BASE_URL, None, TAG, True))
    assert result.returncode == 0, result.stderr + result.stdout
    assert calls == ["uv tool list", f"uv tool install --upgrade {PYPI}"]
    assert f"from PyPI ({PYPI})" in result.stdout and f"Version: {TAG}" in result.stdout
    assert "could not be reached" not in result.stdout


def test_a_release_pypi_does_not_have_is_installed_from_its_git_tag(tmp_path) -> None:
    script = install_script(BASE_URL, None, TAG, True)
    result, calls = _run(tmp_path, script, STUB_FAIL="botrbac==")
    assert result.returncode == 0, result.stderr + result.stdout
    assert calls == [
        "uv tool list",
        f"uv tool install --upgrade {PYPI}",
        f"uv tool install --upgrade {GIT}",
    ]
    assert f"PyPI does not have {PYPI} (or could not be reached)" in result.stdout
    assert "botrbac doctor" in (tmp_path / "calls.log").read_text()  # and the setup went on


def test_pipx_takes_the_same_paths(tmp_path) -> None:
    for name, script, env, wanted in (
        ("off", install_script(BASE_URL, None, TAG), {}, [f"pipx install --force {GIT}"]),
        ("on", install_script(BASE_URL, None, TAG, True), {}, [f"pipx install --force {PYPI}"]),
        (
            "miss",
            install_script(BASE_URL, None, TAG, True),
            {"STUB_FAIL": "botrbac=="},
            [f"pipx install --force {PYPI}", f"pipx install --force {GIT}"],
        ),
    ):
        folder = tmp_path / name
        folder.mkdir()
        result, calls = _run(folder, script, tools=("pipx",), **env)
        assert result.returncode == 0, result.stderr + result.stdout
        assert calls == ["pipx list --short", *wanted]


def test_an_install_that_fails_both_ways_stops_before_anything_else(tmp_path) -> None:
    script = install_script(BASE_URL, None, TAG, True)
    result, calls = _run(tmp_path, script, STUB_FAIL="install")
    assert result.returncode == 1 and "uv could not install botrbac" in result.stderr
    assert len(calls) == 3
    assert "botrbac" not in (tmp_path / "calls.log").read_text().replace(PYPI, "").replace(GIT, "")


@pytest.mark.parametrize(
    ("repo", "ref", "source"),
    [(None, SHA, f"git+{DEFAULT_SOURCE_REPO}@{SHA}"), (FORK, TAG, f"git+{FORK}@{TAG}")],
)
def test_a_commit_or_a_fork_never_goes_through_pypi(tmp_path, repo, ref, source) -> None:
    result, calls = _run(tmp_path, install_script(BASE_URL, repo, ref, True))
    assert result.returncode == 0, result.stderr + result.stdout
    assert calls == ["uv tool list", f"uv tool install --upgrade {source}"]
    assert "PyPI" not in result.stdout


# ---- an install under the old package name ---------------------------------------------

OLD = "scoped-drive-mcp v0.1.0"
SOURCE = f"git+{DEFAULT_SOURCE_REPO}@{SHA}"


def _command(tmp_path: Path) -> Path:
    return tmp_path / "bin" / "botrbac"


def test_an_old_install_is_replaced_first_and_removed_only_after(tmp_path) -> None:
    script = install_script(BASE_URL, None, SHA)
    result, calls = _run(tmp_path, script, STUB_TOOLS=f"ruff v0.9.0\n- ruff\n{OLD}\n- botrbac")
    assert result.returncode == 0, result.stderr + result.stdout
    assert calls == [
        "uv tool list",
        # Over the old package's `botrbac` command, which a plain install refuses to touch.
        f"uv tool install --upgrade --force {SOURCE}",
        "uv tool dir --bin",
        "uv tool uninstall scoped-drive-mcp",
        # So uv records the command as the new package's again; the command is back already.
        f"uv tool install --upgrade {SOURCE}",
    ]
    assert "old package name (scoped-drive-mcp)" in result.stdout
    assert _command(tmp_path).is_symlink() and os.access(_command(tmp_path), os.X_OK)
    assert sorted(p.name for p in (tmp_path / "bin").iterdir() if "keep" in p.name) == []


def test_the_command_survives_the_uninstall_with_no_network_for_the_relink(tmp_path) -> None:
    """uv deletes `botrbac` when the old package goes, and a hook whose command is missing
    lets every call through. With no network the re-link fails: the command must be there
    anyway, working, and the rest of the setup (the hook, doctor) must still run."""
    script = install_script(BASE_URL, None, SHA)
    result, calls = _run(tmp_path, script, STUB_TOOLS=OLD, STUB_OFFLINE="1")
    # The stand-in really did what uv does: the command was gone when uninstall returned.
    assert (tmp_path / "calls.log.absent").read_text() == "gone\n"
    assert calls[-2:] == [
        "uv tool uninstall scoped-drive-mcp",
        f"uv tool install --upgrade {SOURCE}",
    ]
    assert result.returncode == 0, result.stderr + result.stdout
    command = _command(tmp_path)
    assert command.is_symlink() and command.resolve() == tmp_path / "bin" / "botrbac.real"
    assert subprocess.run([str(command), "status"], capture_output=True).returncode == 0  # noqa: S603
    assert "The botrbac command is in" in result.stdout
    log = (tmp_path / "calls.log").read_text()
    assert "botrbac hooks install claude-code" in log and "botrbac doctor" in log
    assert not [p for p in (tmp_path / "bin").iterdir() if "keep" in p.name]


def test_the_command_is_put_back_when_the_script_is_stopped_mid_uninstall(tmp_path) -> None:
    """The copy is restored on the way out too, so no exit leaves the command missing."""
    script = install_script(BASE_URL, None, SHA).replace(
        'run uv tool uninstall "$OLD_NAME" || removed=no',
        'run uv tool uninstall "$OLD_NAME" || removed=no; exit 7',
    )
    assert "exit 7" in script
    result, _ = _run(tmp_path, script, STUB_TOOLS=OLD)
    assert result.returncode == 7
    assert (tmp_path / "calls.log.absent").exists()
    assert _command(tmp_path).is_symlink() and os.access(_command(tmp_path), os.X_OK)


def test_an_old_install_stays_when_the_new_one_cannot_be_installed(tmp_path) -> None:
    script = install_script(BASE_URL, None, TAG, True)
    result, calls = _run(tmp_path, script, STUB_TOOLS=OLD, STUB_FAIL="install")
    assert result.returncode == 1
    assert not any("uninstall" in call for call in calls), calls
    assert _command(tmp_path).is_symlink()


def test_an_old_install_moves_to_the_pypi_release_or_its_tag(tmp_path) -> None:
    script = install_script(BASE_URL, None, TAG, True)
    one = tmp_path / "one"
    one.mkdir()
    result, calls = _run(one, script, STUB_TOOLS=OLD)
    assert result.returncode == 0, result.stderr + result.stdout
    assert calls[1:] == [
        f"uv tool install --upgrade --force {PYPI}",
        "uv tool dir --bin",
        "uv tool uninstall scoped-drive-mcp",
        f"uv tool install --upgrade {PYPI}",
    ]
    two = tmp_path / "two"
    two.mkdir()
    result, calls = _run(two, script, STUB_TOOLS=OLD, STUB_FAIL="botrbac==")
    assert result.returncode == 0, result.stderr + result.stdout
    # Checked again from what was really installed, not from PyPI.
    assert calls[1:] == [
        f"uv tool install --upgrade --force {PYPI}",
        f"uv tool install --upgrade --force {GIT}",
        "uv tool dir --bin",
        "uv tool uninstall scoped-drive-mcp",
        f"uv tool install --upgrade {GIT}",
    ]


def test_pipx_moves_an_old_install_too(tmp_path) -> None:
    script = install_script(BASE_URL, None, SHA)
    result, calls = _run(tmp_path, script, tools=("pipx",), STUB_TOOLS="scoped-drive-mcp 0.1.0")
    assert result.returncode == 0, result.stderr + result.stdout
    assert calls == [
        "pipx list --short",
        f"pipx install --force {SOURCE}",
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
        # The new name.
        "uv tool uninstall botrbac",
        "pipx uninstall botrbac",
        "uv tool uninstall scoped-drive-mcp && uv tool install botrbac",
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
        "uv tool install --upgrade botrbac==0.2.0",
        f"uv tool install --upgrade {GIT}",
        f"uv tool install --upgrade --force {GIT}",
    ],
)
def test_installing_or_upgrading_botrbac_from_an_agent_is_refused(command) -> None:
    # Putting botrbac in again replaces the code the hook runs (an install from another
    # source, or `--force` over the command): the person does that, not the agent.
    why = refusal("Bash", {"command": command})
    assert why and "reinstall botrbac" in why


# ---- the guides ------------------------------------------------------------------------


def test_with_the_flag_the_agent_guide_asks_pypi_first_with_git_as_the_way_on() -> None:
    guide = setup_markdown(BASE_URL, None, TAG, True)
    assert f"uv tool install {PYPI}" in guide and f"pipx install {PYPI}" in guide
    assert f"`uv tool install {GIT}` (or `pipx install {GIT}`)" in guide
    assert "(`==0.2.0` is the version this site runs" in guide
    assert not _BARE_PYPI.search(guide)
    # No version, a commit or a fork: git only, flag or no flag.
    for guide in (
        setup_markdown(BASE_URL, from_pypi=True),
        setup_markdown(BASE_URL, None, SHA, True),
        setup_markdown(BASE_URL, FORK, TAG, True),
    ):
        assert "PyPI" not in guide and "uv tool install git+" in guide and "{{" not in guide


def test_the_guides_never_send_anyone_to_uninstall_the_old_package_by_hand() -> None:
    """`uv tool uninstall scoped-drive-mcp` deletes the botrbac command, leaving agents
    unguarded: the way to move an old install is the installer, which keeps the command."""
    guide = setup_markdown(BASE_URL)
    assert "Do not uninstall it" in guide and "/terminal/install.sh | sh -s --" in guide
    assert "uv tool uninstall scoped-drive-mcp" not in guide
    terminal = (REPO / "docs" / "terminal.md").read_text()
    reference = (REPO / "docs" / "terminal-reference.md").read_text()
    assert "on its own deletes the `botrbac` command" in reference
    assert "uv tool uninstall scoped-drive-mcp &&" not in terminal + reference
    assert "Remove the program: `uv tool uninstall botrbac`" in terminal
    for path in ("docs/terminal.md", "docs/terminal-agent-setup.md", "CONTRIBUTING.md"):
        assert "the package is named `scoped-drive-mcp`" not in (REPO / path).read_text(), path


# ---- scripts/changelog-required --------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],  # noqa: S607
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.mark.parametrize(
    ("heading", "passes"),
    [
        ("## [0.3.0] - 2026-12-20", True),  # the version pyproject.toml now carries
        ("## [9.9.9] - 2026-12-20", False),  # some other version: not a release of this tree
        ("## [0.2.0] - 2026-12-20", False),
        ("## [0.3.0]", False),
    ],
)
def test_only_the_heading_of_pyprojects_version_stands_in_for_a_changelog_line(
    tmp_path, heading, passes
) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.py").write_text("x = 1\n")
    (repo / "pyproject.toml").write_text('[project]\nname = "botrbac"\nversion = "0.2.0"\n')
    (repo / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n\n- Old line.\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "switch", "-q", "-c", "work")
    (repo / "src" / "a.py").write_text("x = 2\n")
    (repo / "pyproject.toml").write_text('[project]\nname = "botrbac"\nversion = "0.3.0"\n')
    (repo / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## [Unreleased]\n\n{heading}\n\n- Old line.\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "release")
    result = subprocess.run(  # noqa: S603
        ["bash", str(REPO / "scripts" / "changelog-required"), "main"],  # noqa: S607
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) is passes, result.stdout + result.stderr
    if passes:
        assert "changelog: a release (0.3.0)" in result.stdout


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


@pytest.mark.parametrize(
    "name", ["release.yml", "tag-release.yml", "mcp-registry.yml", "codeql.yml", "scorecard.yml"]
)
def test_new_workflows_grant_nothing_to_write_at_the_top(name) -> None:
    text = (WORKFLOWS / name).read_text()
    top = re.search(r"^permissions: (.*)$", text, re.MULTILINE)
    assert top and top.group(1) in ("{}", "read-all"), name
    assert "secrets." not in text, f"{name} must not use stored secrets"
    assert "pull_request_target" not in text


def test_the_release_workflow_publishes_only_a_checked_tag_without_a_token() -> None:
    text = (WORKFLOWS / "release.yml").read_text()
    # A pushed tag, or tag-release.yml asking for one; asked for on a branch, it does nothing.
    on = re.search(r"^on:\n((?:  .*\n)+)", text, re.MULTILINE)
    assert on and re.sub(r" *#.*\n", "", on[1]) == (
        '  push:\n    tags: ["v*"]\n  workflow_dispatch:\n'
    )
    jobs = dict(re.findall(r"^  ([a-z-]+):\n((?:    .*\n|\n)+)", text.split("\njobs:\n")[1], re.M))
    order = ["verify", "checks", "build", "provenance", "publish", "github-release", "mcp-registry"]
    assert list(jobs) == order
    assert "    if: github.ref_type == 'tag'\n" in jobs["verify"]
    assert 'scripts/release.py check "$GITHUB_REF_NAME"' in jobs["verify"]
    assert "uses: ./.github/workflows/ci.yml" in jobs["checks"]
    assert "workflow_call:" in (WORKFLOWS / "ci.yml").read_text()
    for step in ("uv build", "twine==", "scripts/release.py wheel", "run: scripts/smoke-install"):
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
        "mcp-registry": ["id-token"],
    }
    # The registry entry comes last: a release never waits for it.
    assert "needs: [verify, github-release]" in jobs["mcp-registry"]
    assert "uses: ./.github/workflows/mcp-registry.yml" in jobs["mcp-registry"]


def test_the_registry_workflow_publishes_only_a_released_version() -> None:
    text = (WORKFLOWS / "mcp-registry.yml").read_text()
    assert "\non:\n  workflow_call:\n  workflow_dispatch:\n\n" in text
    assert "github.ref == 'refs/heads/main' || startsWith(github.ref, 'refs/tags/v')" in text
    assert re.findall(r"^ +([a-z-]+): write$", text, re.M) == ["id-token"]
    # In this order: the tag exists, the download is the one we pinned, then sign in and publish.
    steps = ["git ls-remote --exit-code --tags", "sha256sum --check", "login github-oidc"]
    assert [text.index(step) for step in steps] == sorted(text.index(step) for step in steps)
    assert re.search(r"PUBLISHER_SHA256: [0-9a-f]{64}\n", text)


def test_the_runbook_names_the_real_check_names_and_publisher() -> None:
    runbook = (REPO / "docs" / "maintainers" / "releasing.md").read_text()
    ci = (WORKFLOWS / "ci.yml").read_text()
    required = re.findall(r'\{"context": "([^"]+)"\}', runbook)
    assert required[:2] == ["Lint and test", "Dependency audit"]
    for name in required[:2]:
        assert f"    name: {name}\n" in ci, (
            f"ci.yml has no job named {name!r}; fix docs/maintainers/releasing.md"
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
