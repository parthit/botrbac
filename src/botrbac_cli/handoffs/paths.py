"""Which files a handoff may hold, asked on both sides about every path.

A path names a file on the other person's computer, so it must mean the same file on every kind
of disk, stay inside the project, and never be one that runs by itself or holds secrets. The
names of those last two kinds are the shared list (`secretfiles.py`); a few more are here. A
person can let one exact file through (`--allow-file`, `--allow-secret`), on their own computer
and for that handoff only. The rest cannot be let through at all.
"""

import re
import unicodedata
from collections.abc import Collection, Iterable
from pathlib import Path

from ..sandbox.vmclone import protected
from ..secretfiles import _fold, _globs, _lookalike, _match, _spellings, runs_later, secret_file

MAX_PATH = 1024
# CI, and files that agents read as orders. The shared RUNS_LATER_GLOBS is also what the
# sandbox refuses to write, and an agent may well write these there; in work that comes from
# another computer a person looks at each one. No list like this is complete: `apply` shows the
# whole diff, and `accept` works in a folder of its own.
ALSO_RUN_GLOBS = (
    # CI.
    "**/.github/**", "**/.gitlab/**", "**/.gitlab-ci.*", "**/.gitea/**", "**/.forgejo/**",
    "**/.travis.yml", "**/azure-pipelines*.y*ml", "**/.azure-pipelines/**", "**/.azuredevops/**",
    "**/bitbucket-pipelines.y*ml", "**/Jenkinsfile*", "**/.buildkite/**", "**/.drone.*",
    "**/.woodpecker.y*ml", "**/.woodpecker/**", "**/.teamcity/**", "**/appveyor.yml",
    "**/.appveyor.yml", "**/.cirrus.*", "**/.semaphore/**", "**/.tekton/**", "**/.harness/**",
    "**/.builds/**", "**/.build.yml", "**/buildspec.y*ml", "**/cloudbuild.y*ml", "**/codefresh.yml",
    "**/.codefresh/**", "**/wercker.yml", "**/bitrise.yml", "**/codemagic.yaml",
    # Agents: what they read as orders, their settings, hooks and servers.
    "**/AGENTS.md", "**/AGENTS.*.md", "**/AGENT.md", "**/CLAUDE.md", "**/CLAUDE.*.md",
    "**/GEMINI.md", "**/QWEN.md", "**/CRUSH.md", "**/WARP.md", "**/CODEBUDDY.md", "**/SKILL.md",
    "**/mcp.json", "**/.mcp/**", "**/.agents/**", "**/.agent/**", "**/.skills/**",
    "**/.codex/**", "**/.gemini/**", "**/.cursor/**", "**/.cursorrules", "**/.windsurf/**",
    "**/.windsurfrules", "**/.clinerules*", "**/.clinerules/**", "**/.roo/**", "**/.roorules*",
    "**/.roomodes", "**/.kilocode/**", "**/.kilocodemodes", "**/.kiro/**", "**/opencode.json*",
    "**/.opencode/**", "**/.continue/**", "**/.continuerules", "**/.aider*", "**/.goosehints",
    "**/.goose/**", "**/.junie/**", "**/.trae/**", "**/.augment/**", "**/.augment-guidelines",
    "**/.amazonq/**", "**/.qwen/**", "**/.crush/**", "**/crush.json", "**/.crush.json",
    "**/.factory/**", "**/.amp/**", "**/.openhands/**", "**/.copilot/**", "**/.warp/**",
    "**/.codebuddy/**", "**/.tabnine/**", "**/.devin/**", "**/.vibe/**", "**/.idx/**", "**/.rules",
)  # fmt: skip
_ALSO = _globs(ALSO_RUN_GLOBS)
# Names that Windows opens as a device, with any ending (`nul.txt`).
_DEVICE = re.compile(
    r"(?i)\A(?:con|prn|aux|nul|conin\$|conout\$|clock\$|com[0-9\u00b9\u00b2\u00b3]"
    r"|lpt[0-9\u00b9\u00b2\u00b3])[ ]*(?:\..*)?\Z"
)
_NOT_IN_NAMES = frozenset('<>:"|?*\\')
_UNSEEN = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


def never(path: object) -> str | None:
    """Why no handoff may ever hold `path`, whatever a person allows, or None."""
    if not isinstance(path, str) or not path:
        return "not a name"
    if len(path) > MAX_PATH or path.count("/") > 100:
        return "too long a name"
    if any(unicodedata.category(ch) in _UNSEEN for ch in path):
        return "a name with control or invisible characters"
    why = protected(path)
    if why:
        return why
    for part in path.split("/"):
        seen = _lookalike(part).rstrip(". ")
        if seen == ".git":
            return "inside .git (hooks and config there run code)"
        if seen == ".gitmodules":
            return "a list of submodules"
        if _NOT_IN_NAMES & set(part):
            return "a name some computers cannot hold"
        if _DEVICE.match(part) or _DEVICE.match(_lookalike(part)):
            return "a name a Windows computer opens as a device"
    return None


def runs(path: str) -> bool:
    """Would this file run, or steer an agent or CI, without anyone starting it?"""
    return runs_later(path) or any(
        _match(glob, parts) for parts in _spellings(path) for glob in _ALSO
    )


def refused(
    path: object, allowed: Collection[str] = (), secrets: Collection[str] = ()
) -> str | None:
    """Why this handoff may not hold `path`, or None. `allowed` and `secrets`: the exact files a
    person at this computer let through, with `--allow-file` and `--allow-secret`."""
    why = never(path)
    if why or not isinstance(path, str):
        return why
    if path not in secrets and secret_file(path):
        return "a file that usually holds secrets"
    if path not in allowed and runs(path):
        return "a file that runs by itself, or steers agents or CI"
    return None


def twice(paths: Iterable[str]) -> list[str]:
    """Names that some disk would read as a file named before them."""
    seen: set[str] = set()
    out = []
    for path in paths:
        if _fold(path) in seen:
            out.append(path)
        seen.add(_fold(path))
    return out


def through_link(root: Path, path: str) -> bool:
    """Does the way to `path` under `root` go through a link, or is it one itself?"""
    here = root
    for part in path.split("/"):
        here = here / part
        if here.is_symlink():
            return True
    return False
