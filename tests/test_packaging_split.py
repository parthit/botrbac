"""What `pip install botrbac` is: the CLI and only its packages, the server behind the
`server` extra, the Pythons it claims, and the description PyPI shows.

Each test replaces a sentence someone would otherwise have to remember when adding an import
or a dependency. docs/maintainers/releasing.md ("What is in the package") is the prose version.
"""

import ast
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import hatch_build

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"
PROJECT = tomllib.loads((REPO / "pyproject.toml").read_text())
CI = (REPO / ".github" / "workflows" / "ci.yml").read_text()

sys.path.insert(0, str(REPO / "scripts"))
import release  # noqa: E402 - scripts/release.py

# The module each requirement is imported as, where the two names differ.
IMPORT_NAME = {
    "google-api-python-client": "googleapiclient",
    "google-auth": "google",
    "google-auth-oauthlib": "google_auth_oauthlib",
    "pydantic-settings": "pydantic_settings",
    "python-dotenv": "dotenv",
    "python-multipart": "python_multipart",
    "upstash-redis": "upstash_redis",
    "vercel-blob": "vercel",
    "pyjwt": "jwt",
}
# Packages a requirement always installs and whose own API the code uses directly.
COMES_WITH = {
    "mcp": {"anyio", "pydantic", "starlette"},
    "jinja2": {"markupsafe"},
    "pydantic-settings": {"pydantic"},
}


def _name(requirement: str) -> str:
    return re.split(r"[\[<>=!~; ]", requirement, maxsplit=1)[0].lower()


def _modules(requirements: list[str]) -> set[str]:
    names = {_name(r) for r in requirements}
    found = {IMPORT_NAME.get(n, n.replace("-", "_")) for n in names}
    for name in names:
        found |= COMES_WITH.get(name, set())
    return found


def _third_party(package: str) -> dict[str, str]:
    """Top-level modules `package` imports that are not the standard library: {module: file}."""
    found: dict[str, str] = {}
    for path in sorted((SRC / package).rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                if top not in sys.stdlib_module_names:
                    found.setdefault(top, str(path.relative_to(REPO)))
    return found


BASE = PROJECT["project"]["dependencies"]
EXTRAS = PROJECT["project"]["optional-dependencies"]

# ---- the line between the command and the server ------------------------------------------


def test_the_command_imports_only_what_a_plain_install_has() -> None:
    """A module the CLI imports must be one of `dependencies`: anything else is missing on
    every computer that ran `pip install botrbac`."""
    allowed = _modules(BASE) - COMES_WITH["mcp"] | {"botrbac_cli"}
    strays = {m: f for m, f in _third_party("botrbac_cli").items() if m not in allowed}
    assert not strays, (
        f"botrbac_cli imports {strays}. Add the package to `dependencies` in pyproject.toml "
        "(every install gets it), or keep the import out of the CLI."
    )
    assert {_name(r) for r in BASE} == release.BASE_REQUIRES, (
        "scripts/release.py (BASE_REQUIRES) checks the built wheel against this list"
    )


def test_the_server_imports_only_what_the_server_extra_has() -> None:
    allowed = _modules(BASE) | _modules(EXTRAS["server"]) | {"scoped_drive_mcp", "botrbac_cli"}
    strays = {m: f for m, f in _third_party("scoped_drive_mcp").items() if m not in allowed}
    assert not strays, (
        f"scoped_drive_mcp imports {strays}. Add the package to the `server` extra in "
        "pyproject.toml; `botrbac[server]` installs would not have it."
    )
    assert set(EXTRAS) == release.WHEEL_EXTRAS


def test_the_two_lists_do_not_overlap() -> None:
    base = {_name(r) for r in BASE}
    assert not base & {_name(r) for r in EXTRAS["server"]}
    assert base == {"mcp", "httpx", "cryptography"}, (
        "A new package for every `pip install botrbac` is a decision: it lands on each "
        "computer that runs the CLI. Change this test with it, on purpose."
    )


# ---- a checkout and the hosted site still get the server -----------------------------------


def test_the_site_group_is_what_puts_the_server_on_vercel() -> None:
    """Vercel installs with `uv sync --no-dev`: the project, its plain dependencies, and every
    default group but `dev`. The server's packages reach the site through the `site` group."""
    groups = PROJECT["dependency-groups"]
    assert groups["site"] == ["botrbac[server]"]
    assert PROJECT["tool"]["uv"]["default-groups"] == ["dev", "site"]
    assert not any("botrbac[" in r for r in groups["dev"]), "`--no-dev` would drop the server"
    # The version Vercel runs, whatever range the package allows.
    assert (REPO / ".python-version").read_text().strip() == "3.12"


def test_what_vercel_installs_has_every_server_package_and_no_dev_tool() -> None:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv not installed")
    exported = subprocess.run(  # noqa: S603 (fixed argv)
        [uv, "export", "--frozen", "--no-dev", "--no-hashes", "--no-emit-project", "-q"],
        cwd=REPO,
        capture_output=True,
        text=True,
    )
    if exported.returncode != 0:
        pytest.skip(f"uv export failed: {exported.stderr.strip()[:200]}")
    pinned = {
        line.split("==")[0].lower()
        for line in exported.stdout.splitlines()
        if "==" in line and not line.startswith(" ")
    }
    wanted = {_name(r) for r in [*BASE, *EXTRAS["server"]]}
    assert wanted <= pinned, f"`uv sync --no-dev` would leave out {sorted(wanted - pinned)}"
    assert not pinned & {"pytest", "ruff", "mypy", "hatchling", "mfusepy"}


# ---- which Pythons ---------------------------------------------------------------------------


def test_the_pythons_the_package_claims_are_the_ones_ci_runs() -> None:
    project = PROJECT["project"]
    assert project["requires-python"] == ">=3.12"
    claimed = sorted(
        c.rsplit(" :: ", 1)[1]
        for c in project["classifiers"]
        if re.fullmatch(r"Programming Language :: Python :: 3\.\d+", c)
    )
    assert claimed == ["3.12", "3.13", "3.14"]
    compat = CI.split("\n  compat:\n", 1)[1].split("\n  package:\n", 1)[0]
    install = CI.split("\n  install:\n", 1)[1]
    # 3.12 is "Lint and test" (.python-version); the rest have their own test job.
    assert f"python: {claimed[1:]}".replace("'", '"') in compat
    assert f"python: {claimed}".replace("'", '"') in install
    assert "runs-on: ubuntu-latest" in install
    assert "run: scripts/smoke-install" in install and "needs: package" in install
    # macOS: the one macOS job installs the same wheel with the oldest and newest Python.
    macos = CI.split("\n  cli-macos:\n", 1)[1].split("\n  compat:\n", 1)[0]
    assert "runs-on: macos-latest" in macos and "needs: package" in macos
    for word in (claimed[0], claimed[-1]):
        assert f"run: scripts/smoke-install dist/*.whl {word}\n" in macos
    for word in claimed:
        assert word in (REPO / "README.md").read_text().split("\n\n", 2)[1], (
            f"the README's Python badge does not name {word}"
        )
    # The systems it names are the ones the install checks cover.
    systems = {c for c in project["classifiers"] if c.startswith("Operating System")}
    assert systems == {"Operating System :: MacOS", "Operating System :: POSIX :: Linux"}


def _cli_changed(*paths: str) -> bool:
    done = subprocess.run(  # noqa: S603
        ["bash", str(REPO / "scripts" / "cli-changed")],  # noqa: S607
        input="".join(f"{p}\n" for p in paths),
        text=True,
        capture_output=True,
        check=False,
    )
    assert done.returncode in (0, 1), done.stderr
    return done.returncode == 0


def test_a_pull_request_runs_the_macos_job_only_when_it_changes_the_cli() -> None:
    macos = CI.split("\n  cli-macos:\n", 1)[1].split("\n  compat:\n", 1)[0]
    assert "    if: needs.package.outputs.cli == 'true'\n" in macos
    package = CI.split("\n  package:\n", 1)[1].split("\n  install:\n", 1)[0]
    assert "      cli: ${{ steps.cli.outputs.changed }}\n" in package
    assert (
        "fetch-depth: 2" in package
        and "scripts/cli-changed || { [ $? -eq 1 ] && changed=false; }" in package
    )
    # Anything but a pull request (main, the weekly run, a release) always runs it, and so
    # does a diff that cannot be read: the answer starts as true.
    step = package.split("id: cli\n", 1)[1].split("\n      - uses:", 1)[0]
    assert step.index("changed=true") < step.index('"$EVENT" = pull_request')

    for path in (
        "src/botrbac_cli/main.py",
        "src/botrbac_cli/sandbox/run.py",
        "src/scoped_drive_mcp/terminal/ingest.py",
        "tests/test_terminal_cli.py",
        "tests/terminal_helpers.py",
        "tests/dash.py",
        "tests/conftest.py",
        "scripts/smoke-install",
        "scripts/cli-changed",
        "pyproject.toml",
        "uv.lock",
        ".github/workflows/ci.yml",
    ):
        assert _cli_changed("docs/faq.md", path), path
    assert not _cli_changed()
    assert not _cli_changed(
        "src/scoped_drive_mcp/grants.py",
        "src/scoped_drive_mcp/templates/browse.html",
        "tests/test_kept_out.py",
        "docs/security.md",
        "CHANGELOG.md",
    )
    assert "git diff --name-only --no-renames HEAD^1 HEAD" in package
    # A test file of its own kind runs on Linux only.
    assert not _cli_changed("tests/test_scope.py")
    # Whatever the terminal tests import from tests/ is on the list.
    shared: set[str] = set()
    for path in (REPO / "tests").glob("test_terminal_*.py"):
        text = path.read_text()
        shared |= set(re.findall(r"^\s*from tests\.(\w+) import", text, re.M))
        for names in re.findall(r"^\s*from tests import ([\w, ]+)", text, re.M):
            shared |= {n.strip() for n in names.split(",")}
    assert "dash" in shared and "terminal_helpers" in shared
    for name in sorted(shared):
        assert _cli_changed(f"tests/{name}.py"), name
    # Every test file the job runs is on the list.
    assert 'uv run pytest -q -n auto -m "not wall_clock" tests/test_terminal_*.py' in macos


def test_typed_packages_carry_the_marker() -> None:
    assert "Typing :: Typed" in PROJECT["project"]["classifiers"]
    for package in ("botrbac_cli", "scoped_drive_mcp"):
        assert (SRC / package / "py.typed").is_file()


def test_ci_builds_and_checks_the_package_on_every_pull_request() -> None:
    package = CI.split("\n  package:\n", 1)[1].split("\n  install:\n", 1)[0]
    for step in ("run: uv build", "twine==", "scripts/release.py wheel dist/*.whl"):
        assert step in package, step
    # release.yml calls ci.yml and uploads `dist` itself: one run cannot hold two of a name.
    assert "name: package-check" in package and "name: dist\n" not in CI
    script = (REPO / "scripts" / "smoke-install").read_text()
    for step in (
        "botrbac --version",
        "doctor --json",
        "server packages in a plain install",
        '"botrbac[server] @ file://$wheel"',
        "serve --init",
        "serve --check",
        "import scoped_drive_mcp.server",
    ):
        assert step in script, step


# ---- the description PyPI shows ---------------------------------------------------------------

README = (REPO / "README.md").read_text()


def test_the_pypi_description_has_no_link_that_only_works_in_the_repository() -> None:
    assert hatch_build.relative_targets(README), "the README links to docs/ relatively"
    text = hatch_build.pypi_readme(README, "1.2.3")
    assert hatch_build.relative_targets(text) == []
    assert not release._RELATIVE_LINK.search(text)
    # Pages open at this version's tag; pictures come from the raw file.
    assert "](https://github.com/parthit/botrbac/blob/v1.2.3/docs/security.md)" in text
    assert (
        'src="https://raw.githubusercontent.com/parthit/botrbac/v1.2.3/docs/images/files.png"'
        in text
    )
    assert "](https://github.com/parthit/botrbac/blob/v1.2.3/docs/images/request.png)" in text
    assert "](https://github.com/parthit/botrbac/blob/v1.2.3/docs/mailbox.md#mailbox)" in text
    # Anchors on the page and addresses that were absolute are as they were.
    assert "](#run-your-own-copy)" in text and "](https://botrbac.com)" in text
    assert "blob/v1.2.3/https" not in text and "blob/v1.2.3/#" not in text


def test_the_pypi_description_says_how_to_install_before_anything_else() -> None:
    text = hatch_build.pypi_readme(README, "1.2.3")
    headings = re.findall(r"^## (.+)$", text, re.MULTILINE)
    assert headings[0] == "Install" and headings[1:] == re.findall(r"^## (.+)$", README, re.M)
    install = text.split("\n## Install\n", 1)[1].split("\n## ", 1)[0]
    for line in (
        "pip install botrbac ",
        'pip install "botrbac[server]"',
        "uv tool install botrbac",
        "Python 3.12 or newer",
        "botrbac serve --init",
        "blob/v1.2.3/docs/self-hosting.md#run-it-from-the-package",
        "This page describes version 1.2.3.",
    ):
        assert line in install, line
    # Every heading the Install section links to exists.
    for page, anchor in re.findall(r"blob/v1\.2\.3/(docs/[a-z-]+\.md)#([a-z0-9-]+)", install):
        titles = re.findall(r"^#+ (.+)$", (REPO / page).read_text(), re.MULTILINE)
        slugs = {re.sub(r"[^a-z0-9 -]", "", t.lower()).replace(" ", "-") for t in titles}
        assert anchor in slugs, f"{page} has no heading for #{anchor}"
    assert metadata_ok(text)


def metadata_ok(description: str) -> bool:
    head = (
        "Requires-Python: >=3.12\n"
        + "".join(f"Requires-Dist: {r}\n" for r in BASE)
        + "".join(f"Provides-Extra: {e}\n" for e in EXTRAS)
    )
    return release.metadata_problems(f"{head}\n{description}") == []


def test_the_readme_itself_still_names_no_pypi_install() -> None:
    """The Install section exists only in the description built for PyPI, a page nobody sees
    until the project owns the name there (docs/maintainers/releasing.md, "After the first
    release")."""
    assert "\n## Install\n" not in README and "pip install" not in README
    build = PROJECT["tool"]["hatch"]
    assert PROJECT["project"]["dynamic"] == ["readme"] and "readme" not in PROJECT["project"]
    assert build["metadata"]["hooks"]["custom"] == {"path": "hatch_build.py"}
    # The source distribution builds the wheel, so it needs the hook and the text it reads.
    assert {"/README.md", "/hatch_build.py"} <= set(build["build"]["targets"]["sdist"]["include"])
