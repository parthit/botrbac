"""The Terminal installer's source repository (SOURCE_REPO_URL) and the version it is
pinned to (TERMINAL_INSTALL_REF, or the commit a Vercel deployment runs)."""

import stat
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from scoped_drive_mcp.config import (
    DEFAULT_SOURCE_REPO,
    Settings,
    clean_install_ref,
    clean_source_repo,
)
from scoped_drive_mcp.terminal.feature import install_script, install_source, setup_markdown
from tests import dash
from tests.conftest import BASE_URL, make_settings
from tests.terminal_helpers import terminal_app

FORK = "https://github.com/acme/botrbac-fork"
SHA = "0123456789abcdef0123456789abcdef01234567"
VERCEL = {
    "vercel_git_commit_sha": SHA,
    "vercel_git_provider": "github",
    "vercel_git_repo_owner": "acme",
    "vercel_git_repo_slug": "botrbac-fork",
}

HOSTILE_REPOS = [
    "http://github.com/acme/botrbac",  # not https
    "git@github.com:acme/botrbac.git",
    "https://user:token@github.com/acme/botrbac",  # credentials
    "https://token@github.com/acme/botrbac",
    "https://github.com/acme/botrbac'; rm -rf ~; '",
    'https://github.com/acme/botrbac"><script>alert(1)</script>',
    "https://github.com/acme/botrbac$(id)",
    "https://github.com/acme/botrbac`id`",
    "https://github.com/acme/botrbac;id",
    "https://github.com/acme/botrbac|id",
    "https://github.com/acme/botrbac&id",
    "https://github.com/acme/botrbac id",
    "https://github.com/acme/botrbac\nid",
    "https://github.com/acme/botrbac\\",
    "https://github.com/acme/botrbac?x=1",
    "https://github.com/acme/botrbac#frag",
    "https://github.com/acme/../../etc",
    "https://github.com/acme/botrbac@main",
    "https://github.com",  # no repository
    "https://[::1]/acme/botrbac",
    "https://github.com/acme/{botrbac}",
    "https://github.com/acme/" + "a" * 300,
    "file:///etc/passwd",
    "javascript:alert(1)",
]
HOSTILE_REFS = [
    "v1.0'; rm -rf ~; '",
    "main$(id)",
    "main`id`",
    "main;id",
    "main id",
    "main\nid",
    '"><script>',
    "a..b",
    "main@{1}",
    "-rf",
    "--upload-pack=evil",
    "main~1",
    "main^",
    "a:b",
    "refs/heads/",
    "a//b",
    "a/.b",
    ".hidden",
    "x.lock",
    "a/b.lock",
    "a.lock/b",
    "/main",
    "a" * 200,
]


@pytest.mark.parametrize("value", HOSTILE_REPOS)
def test_a_hostile_source_repo_is_refused_at_load_and_at_render(value) -> None:
    assert clean_source_repo(value) is None
    with pytest.raises(ValidationError):
        make_settings(source_repo_url=value)
    # A caller that skipped Settings still cannot bake it into the script or the guide.
    for text in (install_script(BASE_URL, value, None), setup_markdown(BASE_URL, value, None)):
        assert f"git+{DEFAULT_SOURCE_REPO}" in text
        for part in ("rm -rf", "<script>", "$(id)", "`id`", "token@", "acme"):
            assert part not in text
    assert install_source(value) == f"git+{DEFAULT_SOURCE_REPO}"


@pytest.mark.parametrize("value", HOSTILE_REFS)
def test_a_hostile_install_ref_is_refused_at_load_and_at_render(value) -> None:
    assert clean_install_ref(value) is None
    with pytest.raises(ValidationError):
        make_settings(terminal_install_ref=value)
    script = install_script(BASE_URL, FORK, value)
    assert f"SOURCE='git+{FORK}'" in script and "PINNED=''" in script
    assert install_source(FORK, value) == f"git+{FORK}"


def test_plain_values_pass() -> None:
    assert make_settings().source_repo_url == DEFAULT_SOURCE_REPO
    assert make_settings(source_repo_url="  ").source_repo_url == DEFAULT_SOURCE_REPO
    assert make_settings(source_repo_url=FORK + "/").source_repo_url == FORK
    assert clean_source_repo("https://git.example.org:8443/team/sub/botrbac.git") is not None
    for ref in ("v1.2.3", "v0.1.0", "release/1.2", "release/2026-11", SHA, "main", "unlock", "a.b"):
        assert make_settings(terminal_install_ref=ref).terminal_install_ref == ref
    assert make_settings(terminal_install_ref="").terminal_install_ref is None


def test_settings_read_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("SOURCE_REPO_URL", FORK)
    monkeypatch.setenv("TERMINAL_INSTALL_REF", "v2.0.0")
    settings = Settings()
    assert settings.source_repo_url == FORK and settings.install_ref == "v2.0.0"


def test_a_vercel_deployment_pins_its_own_commit_only_when_built_from_the_source_repo() -> None:
    # Built from SOURCE_REPO_URL: the installer gets the commit the site runs.
    assert make_settings(source_repo_url=FORK, **VERCEL).install_ref == SHA
    shouted = FORK.upper().replace("HTTPS", "https")
    assert make_settings(source_repo_url=shouted, **VERCEL).install_ref == SHA
    assert make_settings(source_repo_url=FORK + ".git", **VERCEL).install_ref == SHA
    # A fork that left SOURCE_REPO_URL at upstream runs a commit upstream may not have.
    assert make_settings(**VERCEL).install_ref is None
    # Not from git, or not GitHub: nothing to pin to.
    assert make_settings(source_repo_url=FORK).install_ref is None
    other = {**VERCEL, "vercel_git_provider": "gitlab"}
    assert make_settings(source_repo_url=FORK, **other).install_ref is None
    # TERMINAL_INSTALL_REF wins.
    explicit = make_settings(source_repo_url=FORK, terminal_install_ref="v1.0.0", **VERCEL)
    assert explicit.install_ref == "v1.0.0"


@pytest.mark.parametrize(
    "sha", ["", "main", SHA[:39], SHA.upper(), SHA + "0", "$(id)" + SHA[5:], SHA[:20] + "'" * 20]
)
def test_an_odd_commit_from_the_host_is_ignored_not_fatal(sha) -> None:
    settings = make_settings(source_repo_url=FORK, **{**VERCEL, "vercel_git_commit_sha": sha})
    assert settings.install_ref is None


def test_install_script_is_pinned_and_still_parses() -> None:
    script = install_script(BASE_URL, FORK, SHA)
    assert f"SOURCE='git+{FORK}@{SHA}'" in script
    assert f"PINNED='{SHA}'" in script and f"SERVER='{BASE_URL}'" in script
    assert "{{" not in script and "parthit" not in script
    for text in (script, install_script(BASE_URL)):
        result = subprocess.run(  # noqa: S603 - the script this repo serves
            ["/bin/sh", "-n"], input=text, text=True, capture_output=True
        )
        assert result.returncode == 0, result.stderr
    assert "PINNED=''" in install_script(BASE_URL)


_STUB = '#!/bin/sh\necho "{name} $*" >> "$STUB_LOG"\n{body}\nexit 0\n'
_BODIES = {
    "uv": "",
    "claude": "",
    "botrbac": f'[ "$1" = status ] && echo "Server:   {BASE_URL}"',
}


def _run_script(tmp_path: Path, script: str) -> tuple[subprocess.CompletedProcess, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in _BODIES.items():
        path = bin_dir / name
        path.write_text(_STUB.format(name=name, body=body))
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    home = tmp_path / "home"
    home.mkdir()
    log = tmp_path / "calls.log"
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(home), "STUB_LOG": str(log)}
    result = subprocess.run(  # noqa: S603 - the script this repo serves
        ["/bin/sh", "-s", "--"], input=script, text=True, capture_output=True, env=env, timeout=30
    )
    return result, log.read_text().splitlines()


def test_the_script_installs_the_pinned_version_and_says_so(tmp_path) -> None:
    result, calls = _run_script(tmp_path, install_script(BASE_URL, FORK, SHA))
    assert result.returncode == 0, result.stderr + result.stdout
    assert f"uv tool install --upgrade git+{FORK}@{SHA}" in calls
    assert f"Version: {SHA}" in result.stdout and "Note:" not in result.stdout
    assert f"botrbac login --server {BASE_URL}" not in calls  # already logged in to this site


def test_the_script_says_when_it_is_not_pinned(tmp_path) -> None:
    result, calls = _run_script(tmp_path, install_script(BASE_URL))
    assert result.returncode == 0, result.stderr + result.stdout
    assert f"uv tool install --upgrade git+{DEFAULT_SOURCE_REPO}" in calls
    assert "does not name a version" in result.stdout and "Version:" not in result.stdout


def test_a_fork_serves_its_own_repository_server_and_version(world, memstore, oauth) -> None:
    c = dash.client(terminal_app(world, memstore, oauth, source_repo_url=FORK, **VERCEL))
    script = c.get("/terminal/install.sh").text
    assert f"SOURCE='git+{FORK}@{SHA}'" in script and f"SERVER='{BASE_URL}'" in script
    guide = c.get("/terminal/setup.md").text
    assert f"uv tool install git+{FORK}@{SHA}" in guide
    assert f"pipx install git+{FORK}@{SHA}" in guide
    assert f"botrbac login --server {BASE_URL}" in guide
    assert f"{FORK}/blob/main/docs/terminal.md" in guide and "{{" not in guide
    for text in (script, guide):
        assert "parthit/botrbac" not in text and "botrbac.com" not in text
    home = c.get("/").text
    assert f'class="nav-github" href="{FORK}"' in home and "parthit/botrbac" not in home
    dash.login(c)
    page = c.get("/terminal").text
    assert f"uv tool install git+{FORK}@{SHA}" in page
    assert f"pipx install git+{FORK}@{SHA}" in page
    # The page's own `site` value used to hide the header and footer links' one.
    assert f'<a href="{FORK}" rel="noopener">GitHub</a>' in page
    assert "parthit/botrbac" not in page
    assert f'href="{FORK}/blob/main/docs/terminal.md#roles"' in c.get("/terminal/roles").text


def test_a_repository_that_is_not_on_github_is_not_called_github(world, memstore, oauth) -> None:
    repo = "https://git.example.org/team/botrbac"
    c = dash.client(terminal_app(world, memstore, oauth, source_repo_url=repo))
    home = c.get("/").text
    assert (
        f'class="nav-github" href="{repo}" rel="noopener" aria-label="Bot RBAC source code"' in home
    )
    assert 'title="Bot RBAC source code"' in home
    assert "<span>View the source code</span>" in home and ">Source code</a>" in home
    for wrong in ("GitHub</a>", "on GitHub", "on the source code", "on Source code"):
        assert wrong not in home, wrong
    assert "PINNED=''" in c.get("/terminal/install.sh").text


def test_an_address_the_script_cannot_carry_is_refused_not_sent_upstream(
    world, memstore, oauth
) -> None:
    """APP_BASE_URL accepts hosts the installer's stricter pattern does not. A computer
    following this site's installer must never be logged in to another site."""
    c = dash.client(terminal_app(world, memstore, oauth, app_base_url="https://my_site.example"))
    for path in ("/terminal/install.sh", "/terminal/setup.md"):
        r = c.get(path)
        assert r.status_code == 503 and "APP_BASE_URL" in r.text
        assert "botrbac.com" not in r.text and "SERVER=" not in r.text


def test_upstream_defaults_are_unchanged(world, memstore, oauth) -> None:
    c = dash.client(terminal_app(world, memstore, oauth))
    assert f"SOURCE='git+{DEFAULT_SOURCE_REPO}'" in c.get("/terminal/install.sh").text
    home = c.get("/").text
    assert f'class="nav-github" href="{DEFAULT_SOURCE_REPO}"' in home
    assert 'aria-label="Bot RBAC on GitHub" title="Bot RBAC on GitHub"' in home
    assert "<span>View on GitHub</span>" in home and ">GitHub</a>" in home
