"""Build hook: the project description PyPI shows, made from README.md.

README.md is written for GitHub: its links and images are relative to the repository, and it
does not tell anyone to install from PyPI (docs/maintainers/releasing.md, "After the first release", says
why). On PyPI relative links go nowhere, and the page is only ever seen once the project owns
the name there. So the description is the README with every relative link pointed at this
version's tag on GitHub and an Install section put in front of the first heading.

`pypi_readme` is plain text in, plain text out; tests/test_packaging_split.py checks it and
scripts/release.py checks the built wheel carries its result.
"""

import re
from pathlib import Path
from typing import Any

from hatchling.metadata.plugin.interface import MetadataHookInterface

REPO = "https://github.com/parthit/botrbac"
RAW = "https://raw.githubusercontent.com/parthit/botrbac"

INSTALL = """\
## Install

```bash
pip install botrbac              # the botrbac command: roles for coding agents on this computer
pip install "botrbac[server]"    # the website and MCP server as well: botrbac serve
```

`uv tool install botrbac` and `pipx install botrbac` work the same way, and `uvx botrbac --help`
runs it without installing. Python 3.12 or newer, on Linux and macOS (on Windows, inside WSL).

| You want | Install | Then |
| --- | --- | --- |
| Coding agents on this computer held to a role (Claude Code, Codex, Cursor, Gemini CLI) | `botrbac` | `botrbac login`, then `botrbac doctor`: [Terminal](docs/terminal.md) |
| Your own copy of the website and MCP server | `botrbac[server]` | `botrbac serve --init`, then `botrbac serve`: [self-hosting](docs/self-hosting.md#run-it-from-the-package) |
| The sandbox's rules-checked filesystem (prototype, needs libfuse) | `botrbac[vm]` | [sandbox VM](docs/sandbox-vm.md) |

This page describes version {version}. What changed: [CHANGELOG.md](CHANGELOG.md).

"""

# `](target)` of a Markdown link or image, and `src="target"` / `href="target"` in HTML.
_MD_TARGET = re.compile(r"\]\(([^)\s]+)\)")
_HTML_TARGET = re.compile(r'\b(src|href)="([^"]+)"')
_ABSOLUTE = re.compile(r"[a-z][a-z0-9+.-]*:|#|//", re.IGNORECASE)
_IMAGE = re.compile(r"\.(png|gif|jpe?g|svg|webp)$", re.IGNORECASE)


def _absolute(target: str, version: str, *, embedded: bool) -> str:
    """`target` as an address that works from anywhere. Anchors on the page and addresses
    that are already absolute are kept."""
    if _ABSOLUTE.match(target):
        return target
    path = target.removeprefix("./")
    if embedded and _IMAGE.search(path.split("#", 1)[0]):
        return f"{RAW}/v{version}/{path}"
    return f"{REPO}/blob/v{version}/{path}"


def pypi_readme(readme: str, version: str) -> str:
    """README.md as PyPI should show it for `version`."""
    first_heading = readme.index("\n## ") + 1
    text = readme[:first_heading] + INSTALL.format(version=version) + readme[first_heading:]
    # An image is embedded (`![alt](x)` or `<img src>`), so it needs the raw file; a link
    # to the same file opens GitHub's page for it.
    text = re.sub(
        r"(!\[[^\]]*)\]\(([^)\s]+)\)",
        lambda m: f"{m.group(1)}]({_absolute(m.group(2), version, embedded=True)})",
        text,
    )
    text = _MD_TARGET.sub(lambda m: f"]({_absolute(m.group(1), version, embedded=False)})", text)
    return _HTML_TARGET.sub(
        lambda m: f'{m.group(1)}="{_absolute(m.group(2), version, embedded=m.group(1) == "src")}"',
        text,
    )


def relative_targets(text: str) -> list[str]:
    """Link and image targets in `text` that only work inside the repository."""
    found = [m.group(1) for m in _MD_TARGET.finditer(text)]
    found += [m.group(2) for m in _HTML_TARGET.finditer(text)]
    return [target for target in found if not _ABSOLUTE.match(target)]


class PyPIReadme(MetadataHookInterface):
    """Sets the `readme` field (declared dynamic in pyproject.toml)."""

    PLUGIN_NAME = "custom"

    def update(self, metadata: dict[str, Any]) -> None:
        readme = (Path(self.root) / "README.md").read_text(encoding="utf-8")
        metadata["readme"] = {
            "content-type": "text/markdown",
            "text": pypi_readme(readme, str(metadata["version"])),
        }
