"""What the release workflow (.github/workflows/release.yml) checks before it publishes.

    python3 scripts/release.py check v0.2.0       # the tag matches the version everywhere
    python3 scripts/release.py notes 0.2.0        # that version's CHANGELOG.md section
    python3 scripts/release.py wheel dist/*.whl   # the wheel holds what it should, nothing else

Standard library only, so it runs before anything is installed.
docs/maintainers/releasing.md is the runbook.
"""

import argparse
import json
import re
import sys
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TAG = re.compile(r"v(\d+\.\d+\.\d+)")
# Top-level names a wheel may hold besides its own .dist-info folder.
WHEEL_PACKAGES = {"botrbac_cli", "scoped_drive_mcp"}
# Files that must be in it: the CLI, the server, a page template and the installer it serves.
WHEEL_NEEDS = (
    "botrbac_cli/main.py",
    "scoped_drive_mcp/server.py",
    "scoped_drive_mcp/serve.py",
    "scoped_drive_mcp/__main__.py",
    "scoped_drive_mcp/templates/base.html",
    "scoped_drive_mcp/templates/terminal_install.sh",
    "scoped_drive_mcp/templates/terminal_setup.md",
)
# What `pip install botrbac` pulls in besides the package: the CLI's needs and no more. The
# server's packages are the `server` extra (pyproject.toml).
BASE_REQUIRES = {"cryptography", "httpx", "mcp"}
WHEEL_EXTRAS = {"server", "vm"}
_REQUIRES = re.compile(r"^Requires-Dist: ([A-Za-z0-9._-]+)[^;]*(?:;(.*))?$")
_RELATIVE_LINK = re.compile(r"\]\((?![a-z][a-z0-9+.-]*:|#)[^)\s]+\)|\b(?:src|href)=\"(?!https?:|#)")
_SECRET_NAME = re.compile(r"(^|/)(\.env(\..*)?|credentials\.json|token\.json|.*\.(pem|key|p12))$")


def project_version(root: Path = ROOT) -> str:
    """`version` in pyproject.toml."""
    return str(tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"])


def cli_version(root: Path = ROOT) -> str:
    """`__version__` in src/botrbac_cli/__init__.py, which `botrbac --version` prints."""
    text = (root / "src" / "botrbac_cli" / "__init__.py").read_text()
    match = re.search(r'^__version__ = "([^"]+)"$', text, re.MULTILINE)
    return match.group(1) if match else ""


def registry_version(root: Path = ROOT) -> str:
    """`version` in server.json, the official MCP Registry entry; "" when there is no entry."""
    path = root / "server.json"
    return str(json.loads(path.read_text()).get("version", "")) if path.is_file() else ""


def locked_version(root: Path = ROOT) -> str:
    """The version uv.lock records for this project."""
    name = tomllib.loads((root / "pyproject.toml").read_text())["project"]["name"]
    for package in tomllib.loads((root / "uv.lock").read_text()).get("package", []):
        if package.get("name") == name and "editable" in package.get("source", {}):
            return str(package.get("version", ""))
    return ""


def changelog_section(version: str, root: Path = ROOT) -> tuple[str, str]:
    """(date, body) of `## [version] - date` in CHANGELOG.md; ("", "") when it is not there."""
    date, lines, inside = "", [], False
    for line in (root / "CHANGELOG.md").read_text().splitlines():
        heading = re.fullmatch(r"## \[([^\]]+)\](?: - (\d{4}-\d{2}-\d{2}))?\s*", line)
        if heading:
            if inside:
                break
            inside = heading.group(1) == version
            date = heading.group(2) or "" if inside else date
            continue
        # The link definitions at the foot of the file belong to no section.
        if inside and re.match(r"\[[^\]]+\]: https?://", line):
            break
        if inside:
            lines.append(line)
    return (date, "\n".join(lines).strip()) if inside or lines else ("", "")


def problems(tag: str, root: Path = ROOT) -> list[str]:
    """Why `tag` cannot be released; empty when everything agrees."""
    match = TAG.fullmatch(tag)
    if not match:
        return [f"the tag is {tag!r}; a release tag looks like v1.2.3"]
    version = match.group(1)
    out = []
    for where, found in (
        ("pyproject.toml", project_version(root)),
        ("src/botrbac_cli/__init__.py (__version__)", cli_version(root)),
        ("uv.lock (run `uv lock`)", locked_version(root)),
        ("server.json (the MCP Registry entry)", registry_version(root)),
    ):
        if found != version:
            out.append(f"{where} says {found or 'nothing'}, the tag says {version}")
    date, body = changelog_section(version, root)
    if not body:
        out.append(f"CHANGELOG.md has no `## [{version}] - YYYY-MM-DD` section with text in it")
    elif not date:
        out.append(f"CHANGELOG.md: the [{version}] heading has no date")
    links = (root / "CHANGELOG.md").read_text()
    if f"\n[{version}]: " not in links:
        out.append(f"CHANGELOG.md has no `[{version}]: …` link at the bottom")
    return out


def metadata_problems(metadata: str) -> list[str]:
    """What is wrong with a wheel's METADATA: what an install pulls in, which Pythons may
    install it, and the description PyPI will show."""
    out = []
    head, _, description = metadata.partition("\n\n")
    base, extras = set(), set()
    for line in head.splitlines():
        found = _REQUIRES.match(line)
        if found and "extra ==" in (found.group(2) or ""):
            continue
        if found:
            base.add(found.group(1).lower())
        if line.startswith("Provides-Extra: "):
            extras.add(line.split(": ", 1)[1])
    if base != BASE_REQUIRES:
        out.append(
            f"`pip install botrbac` would install {sorted(base)}, not {sorted(BASE_REQUIRES)}: "
            "a server package belongs in the `server` extra"
        )
    if extras != WHEEL_EXTRAS:
        out.append(f"the extras are {sorted(extras)}, not {sorted(WHEEL_EXTRAS)}")
    if "Requires-Python: >=3.12\n" not in head + "\n":
        out.append("Requires-Python is not >=3.12")
    if "\n## Install\n" not in description or 'pip install "botrbac[server]"' not in description:
        out.append("the description has no Install section (hatch_build.py)")
    for link in sorted(set(_RELATIVE_LINK.findall(description)))[:5]:
        out.append(f"the description has a link that only works in the repository: {link}")
    return out


def wheel_problems(path: Path, version: str | None = None) -> list[str]:
    """What is wrong with a built wheel: a missing file, or one that should not ship."""
    version = version or project_version()
    out = []
    with zipfile.ZipFile(path) as wheel:
        names = wheel.namelist()
        info = f"botrbac-{version}.dist-info"
        if path.name != f"botrbac-{version}-py3-none-any.whl":
            out.append(f"the wheel is named {path.name}, not botrbac-{version}-py3-none-any.whl")
        for name in names:
            top = name.split("/", 1)[0]
            if top not in WHEEL_PACKAGES and top != info:
                out.append(f"unexpected file: {name}")
            if _SECRET_NAME.search(name) or "/tests/" in f"/{name}":
                out.append(f"must not ship: {name}")
        for name in (*WHEEL_NEEDS, f"{info}/licenses/LICENSE"):
            if name not in names:
                out.append(f"missing: {name}")
        entry = f"{info}/entry_points.txt"
        scripts = wheel.read(entry).decode() if entry in names else ""
        if "botrbac = botrbac_cli.main:main" not in scripts:
            out.append("the `botrbac` command (botrbac_cli.main:main) is not an entry point")
        if f"{info}/METADATA" in names:
            out.extend(metadata_problems(wheel.read(f"{info}/METADATA").decode()))
        else:
            out.append(f"missing: {info}/METADATA")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="the tag matches the version everywhere").add_argument("tag")
    commands.add_parser("notes", help="print a version's changelog section").add_argument("version")
    commands.add_parser("wheel", help="check a built wheel's contents").add_argument(
        "wheel", type=Path
    )
    args = parser.parse_args(argv)
    if args.command == "notes":
        _, body = changelog_section(args.version.removeprefix("v"))
        if not body:
            print(f"CHANGELOG.md has no section for {args.version}", file=sys.stderr)
            return 1
        print(body)
        return 0
    found = problems(args.tag) if args.command == "check" else wheel_problems(args.wheel)
    for line in found:
        print(f"release: {line}", file=sys.stderr)
    if not found:
        print("release: ok")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
