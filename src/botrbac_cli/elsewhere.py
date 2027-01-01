"""Commands that work in another folder than the one the shell is in.

`git -C DIR`, `env -C DIR`, `make -C DIR`, `patch -d DIR`, `git --work-tree=DIR` and the
rest read the names they are given, or write files nobody named, somewhere else. protect.py
checks what a command touches, so it has to look there too. This reads the words only:
what a folder's name resolves to, and whether it holds anything protected, is decided there.
"""

import os
import re
import shlex
from typing import NamedTuple

from .gitcmd import git_command

# The option that names the folder a program works in: (its letter, its long name).
_FOLDER_OPTIONS = {
    **dict.fromkeys(("tar", "bsdtar", "gtar"), ("C", "directory")),
    **dict.fromkeys(("make", "gmake"), ("C", "directory")),
    "ninja": ("C", ""),
    "patch": ("d", "directory"),
    "cpio": ("D", "directory"),
    "curl": ("", "output-dir"),
    "wget": ("P", "directory-prefix"),
}
# Programs that start the one named after them, with the same for each, and their other
# options that take the next word.
_WRAPPERS = {
    "env": (("C", "chdir"), frozenset({"-u", "--unset", "-a", "--argv0"})),
    "sudo": (
        ("D", "chdir"),
        frozenset({"-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt", "-C",
                   "--close-from", "-T", "--command-timeout", "-R", "--chroot", "-r", "--role",
                   "-t", "--type", "-U", "--other-user"}),
    ),
    "doas": (("", ""), frozenset({"-u", "-C"})),
    "nice": (("", ""), frozenset({"-n", "--adjustment"})),
    "exec": (("", ""), frozenset({"-a"})),
}  # fmt: skip
# A folder only known when the command runs, as protect.py marks such text.
UNKNOWN = "\ue000"
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_REDIRECT = re.compile(r"[<>&|]*[<>][<>&|]*")
# git commands that write files of the work tree that the command need not name.
# The everyday ones: an alias, or a program of its own (`git lfs`), is not seen here.
_GIT_TREE = frozenset(
    {"am", "apply", "bisect", "checkout", "checkout-index", "cherry-pick", "clean", "merge", "mv",
     "pull", "read-tree", "rebase", "reset", "restore", "revert", "rm", "sparse-checkout",
     "stash", "submodule", "switch"}
)  # fmt: skip
_GIT_SETS = re.compile(r"(GIT_WORK_TREE|GIT_DIR|GIT_COMMON_DIR)=(\S*)")
_GIT_CONFIG = re.compile(r"GIT_CONFIG_(KEY|VALUE)_\d+=(.*)", re.DOTALL)


def _values(args: list[str], letter: str, long: str) -> list[str]:
    """Every value of an option: `-C DIR`, `-CDIR`, `-xC DIR`, `--directory DIR`,
    `--directory=DIR`, and the shorter spellings of the long name that GNU programs take."""
    found: list[str] = []
    for i, word in enumerate(args):
        following = args[i + 1 : i + 2]
        if word == "--":
            break
        if word.startswith("--"):
            name, eq, value = word[2:].partition("=")
            if name and long.startswith(name):
                found += [value] if eq else following
        elif letter and word.startswith("-") and letter in word:
            value = word[word.index(letter) + 1 :]
            found += [value] if value else following
    return found


def folder_options(name: str, args: list[str]) -> list[str]:
    """The folders a program is told to work in, each counted from the one before."""
    letter, long = _FOLDER_OPTIONS.get(name, ("", ""))
    return _values(args, letter, long) if letter or long else []


def env_split(seg: list[str]) -> list[str]:
    """A command with the text of `env -S 'tee FILE'` as the words env makes of it."""
    at = next((i for i, w in enumerate(seg) if os.path.basename(w) == "env"), None)
    i = len(seg) if at is None else at + 1
    while i < len(seg) and (seg[i].startswith("-") or seg[i - 1] in _WRAPPERS["env"][1] | {"-C"}):
        word = seg[i]
        name, eq, value = word.partition("=")
        long = len(name) > 2 and "--split-string".startswith(name)
        short = re.fullmatch(r"(-[a-zA-Z0]*?)S(.*)", word, re.DOTALL)
        if long or short:
            value = value if long else short[2] if short else ""
            after = i + 1 if (eq if long else value) else i + 2
            value = value or "".join(seg[i + 1 : i + 2])
            try:
                words = shlex.split(value)
            except ValueError:
                words = value.split()
            flags = [short[1]] if short and len(short[1]) > 1 else []
            return [*seg[:i], *flags, *words, *seg[after:]]
        i += 1
    return seg


def unwrapped(seg: list[str], skip: frozenset[str]) -> tuple[list[str], list[str]]:
    """(the folders `env -C DIR` or `sudo -D DIR` moves to, the command it starts there).
    `skip`: other words that may stand before a command."""
    folders: list[str] = []
    i = 0
    while i < len(seg):
        name = os.path.basename(seg[i])
        if name in _WRAPPERS:
            (letter, long), valued = _WRAPPERS[name]
            i += 1
            start = i
            while i < len(seg) and seg[i].startswith("-"):
                own = seg[i] == f"-{letter}" or (
                    seg[i].startswith("--") and len(seg[i]) > 2 and long.startswith(seg[i][2:])
                )
                i += 2 if own or seg[i] in valued else 1
            if letter:
                given = [w for w in seg[start:i] if w != "--"]
                folders += _values(given, letter, long)
        elif _ASSIGNMENT.match(seg[i]) or seg[i] in skip:
            i += 1
        else:
            break
    return folders, seg[i:]


def without_redirects(args: list[str]) -> list[str]:
    """A command's own words: the shell opens a redirect's file in the shell's folder."""
    return [
        word
        for i, word in enumerate(args)
        if not _REDIRECT.fullmatch(word) and not (i and _REDIRECT.fullmatch(args[i - 1]))
    ]


def git_settings(tokens: list[str]) -> tuple[str, ...]:
    """The words of a command line that move git's repository or work tree by variable."""
    return tuple(t for t in tokens if _GIT_SETS.fullmatch(t) or _GIT_CONFIG.fullmatch(t))


class GitPlaces(NamedTuple):
    """Where one git command works."""

    folders: list[str]  # `-C`, each counted from the one before
    trees: list[str]  # the work trees it is pointed at
    moved: bool  # its repository or work tree is not the one its folder is in
    command: str
    words: list[str]  # what follows the command
    writes: bool  # it can write files of the work tree that it does not name


def git_places(args: list[str], settings: tuple[str, ...]) -> GitPlaces:
    """`args`: the words after `git`. `settings`: see git_settings."""
    at = git_command(args)
    own = args[: len(args) if at is None else at]
    folders: list[str] = []
    trees: list[str] = []
    moved = False
    for i, word in enumerate(own):
        name, eq, value = word.partition("=")
        value = value if eq else "".join(own[i + 1 : i + 2])
        if word == "-C":
            folders.append(value)
        elif name == "--work-tree":
            trees.append(value)
        elif name == "--git-dir":
            moved = True
        elif name == "--config-env" and "core.worktree=" in word.lower() + value.lower():
            trees.append(UNKNOWN)  # the variable it names holds the folder
        elif word == "-c":
            value = "".join(own[i + 1 : i + 2])
            if value.lower().startswith("core.worktree="):
                trees.append(value.partition("=")[2])
    pairs = [m for m in map(_GIT_CONFIG.fullmatch, settings) if m]
    if any(m[1] == "KEY" and m[2].lower() == "core.worktree" for m in pairs):
        trees += [m[2] for m in pairs if m[1] == "VALUE"]
    for match in filter(None, map(_GIT_SETS.fullmatch, settings)):
        if match[1] == "GIT_WORK_TREE":
            trees.append(match[2])
        moved = moved or bool(match[2])
    trees = [t for t in trees if t]
    command = args[at] if at is not None else ""
    words = args[at + 1 :] if at is not None else []
    return GitPlaces(folders, trees, moved or bool(trees), command, words, command in _GIT_TREE)


def git_apply_folders(words: list[str]) -> list[str]:
    """`git apply --directory=DIR`, which goes before every name in the patch."""
    return _values(words, "", "directory")[-1:]


# The lines of a patch that name a file.
_PATCH_NAMES = re.compile(
    r"^(?:(?:---|\+\+\+|\*\*\*)[ \t]+|(?:rename|copy) (?:from|to) |Index:[ \t]*)([^\t\r\n]+)", re.M
)
_PATCH_GIT = re.compile(r"^diff --git (.+)$", re.M)


def patch_names(text: str) -> list[str]:
    """The files a patch may write, as it names them, and each without its first folders,
    since `-p` takes off any number of them. Quoted names keep their quotes off and their
    backslashes: see protect.py."""
    found = [m.strip() for m in _PATCH_NAMES.findall(text)]
    for line in _PATCH_GIT.findall(text):
        # `a/x b/x`: a name may hold a space, so every place it could begin.
        found += [line.strip(), *re.split(r'\s+(?="?[a-z]/)', line.strip())]
    return list(dict.fromkeys(found))


def tails(name: str) -> list[str]:
    """`a/b/c` as itself, `b/c` and `c`."""
    parts = [p for p in name.split("/") if p]
    return [name, *("/".join(parts[i:]) for i in range(1, len(parts)))]
