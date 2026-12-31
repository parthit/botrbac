"""Files that hold secrets, files that run code later, and secrets inside text: one list.

The sandbox's file rules (`sandbox/fsrules.py`) and handoffs (`handoffs/`) use the same
names, and the server checks what one person sends another with the same `find_secrets`.

- `secret_file(path)`: is this a file (or in a folder) that usually holds secrets?
- `runs_later(path)`: does writing this file make code run later, outside any sandbox?
- `find_secrets(text, name)`: which lines hold something shaped like a key or a token.
- `find_secrets_in_diff(patch)`: the same for a unified diff, with each finding at the file
  and line it has in the new file.

A `Finding` says where and what kind, never the value: it can be printed, logged and stored.

What this is for is a key sent by accident. It cannot stop someone who hides one on purpose
(split over two lines, encoded, renamed). It reads known shapes, and a long random string
beside a word such as `secret`, `token` or `password`. It does not see a short or guessable
password, or what is inside a binary file.

Every pattern runs in time proportional to the text: runs are possessive or have a length
limit, and one that could start anywhere may only start where a word does. Pure Python, no
other module of this package: the server imports it too.
"""

import fnmatch
import functools
import re
import unicodedata
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

# ---- names of files ------------------------------------------------------------------

# Files and folders that make code run later, when the person runs git, opens the folder in
# an editor or agent, pushes, or `cd`s into it.
RUNS_LATER_GLOBS: tuple[str, ...] = (
    # Git: hooks, and config (core.hooksPath, core.fsmonitor, filter and diff drivers,
    # aliases), also for submodules (.git/modules/...) and worktrees.
    "**/.git/hooks/**",
    "**/.git/config",
    "**/.git/config.worktree",
    "**/.git/modules/**/hooks/**",
    "**/.git/modules/**/config",
    "**/.git/modules/**/config.worktree",
    "**/.git/worktrees/*/config.worktree",
    # `commondir` names the folder git then takes config and hooks from.
    "**/.git/commondir",
    "**/.git/modules/**/commondir",
    "**/.git/worktrees/*/commondir",
    # The `.git` entry itself: a `.git` *file* (`gitdir: elsewhere`) would point git at a
    # config the agent wrote. Inside a `.git` folder, ordinary git work stays allowed.
    "**/.git",
    "**/.gitmodules",  # submodule `update = !command`
    "**/.gitattributes",  # names filter and diff drivers
    "**/.git/info/attributes",  # the same, inside .git
    # Agents and editors: settings that start MCP servers or run hooks. Codex, Gemini CLI
    # and Cursor files as `protect.py` guards them in Terminal.
    "**/.claude/**",
    "**/.mcp.json",
    "**/.gemini/settings.json",
    "**/.cursor/mcp.json",
    "**/.cursor/hooks.json",
    "**/.codex/config.toml",
    "**/.codex/hooks.json",
    "**/.vscode/**",
    "**/.idea/**",
    "**/.devcontainer/**",
    "**/.devcontainer.json",
    "**/.zed/**",
    "**/.fleet/**",
    "**/.vs/**",
    "**/*.code-workspace",
    # Settings that Vim, Neovim and Emacs read from the folder they are opened in.
    "**/.vimrc",
    "**/.nvimrc",
    "**/.exrc",
    "**/.gvimrc",
    "**/.lvimrc",
    "**/.nvim.lua",
    "**/.dir-locals.el",
    "**/.dir-locals-2.el",
    # CI, git hook managers and shell hooks.
    "**/.github/workflows/**",
    "**/.gitlab-ci.yml",
    "**/.circleci/**",
    "**/.envrc",
    "**/.autoenv",
    "**/.autoenv.zsh",
    "**/mise.toml",
    "**/.mise.toml",
    "**/mise.*.toml",
    "**/.mise.*.toml",
    "**/mise/config*.toml",
    "**/mise/conf.d/**",
    "**/.mise/**",
    "**/.config/mise/**",
    "**/.husky/**",
    "**/.huskyrc*",
    "**/.cargo-husky/**",
    "**/.rusty-hook.toml",
    "**/.git-hooks/**",
    "**/.overcommit.yml",
    "**/*captainhook.json",
    "**/*simple-git-hooks.*",
    "**/.lintstagedrc*",
    "**/*lint-staged.config.*",
    "**/grumphp.yml",
    "**/hk.pkl",
    "**/.hk.pkl",
    "**/prek.toml",
    "**/.githooks/**",  # the usual core.hooksPath
    "**/.pre-commit-config.yaml",
    "**/lefthook.*",
    "**/.lefthook.*",
    "**/lefthook-local.*",
    "**/.lefthook-local.*",
    "**/.lefthook/**",
    "**/.lefthook-local/**",
)

# Files that usually hold secrets. A folder here covers everything in it.
SECRET_GLOBS: tuple[str, ...] = (
    "**/.env",
    "**/.env.*",
    "**/id_rsa*",
    "**/id_dsa*",
    "**/id_ecdsa*",
    "**/id_ed25519*",
    "**/*.pem",
    "**/*.key",
    "**/*.p12",
    "**/*.pfx",
    "**/.netrc",
    "**/.npmrc",
    "**/.pypirc",
    "**/.aws",
    "**/.ssh",
    "**/.gnupg",
)

# Templates that hold no secrets by convention.
NOT_SECRETS = frozenset({".env.example", ".env.sample", ".env.template"})

# A name a Windows disk can resolve to another file: a trailing dot or space (`.env.`), an
# 8.3 short name (`ENV~1`), or a `:` stream (`.env:$DATA`). The folder may live on such a disk,
# so these names are always hidden: otherwise they could open a file an fs/deny rule hides.
_WINDOWS_ALIAS = re.compile(r"(?i)(?:[. ]\Z|:|^[^.~]{0,6}~\d{1,6}(?:\.[^.]{0,3})?\Z)")
# A path longer than this is no file of a project; it is answered as a secret one.
_MAX_PATH, _MAX_PARTS = 4096, 200


def _norm(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _fold(text: str) -> str:
    return _norm(text).casefold()


def split(path: str) -> tuple[str, ...]:
    """'a/b/c' -> ('a', 'b', 'c'); '' and '/' are the shared folder itself."""
    return tuple(part for part in path.strip("/").split("/") if part and part != ".")


@functools.lru_cache(maxsize=65536)
def _match(pattern: tuple[str, ...], path: tuple[str, ...]) -> bool:
    """Does the whole of `path` match `pattern`?"""
    if not pattern:
        return not path
    head, rest = pattern[0], pattern[1:]
    if head == "**":
        return any(_match(rest, path[i:]) for i in range(len(path) + 1))
    return bool(path) and fnmatch.fnmatchcase(path[0], head) and _match(rest, path[1:])


def windows_alias(name: str) -> bool:
    """Could a Windows disk open another file under this name?"""
    return name not in (".", "..") and bool(_WINDOWS_ALIAS.search(name))


def _lookalike(name: str) -> str:
    """The name without what a disk or a reader may ignore: invisible characters (an HFS+
    disk opens `.e<U+200C>nv` as `.env`) and full-width or styled letters."""
    seen = "".join(ch for ch in name if unicodedata.category(ch) not in ("Cf", "Cc"))
    return unicodedata.normalize("NFKC", seen).casefold()


def _spellings(path: str) -> Iterator[tuple[str, ...]]:
    """The path as its parts, as each kind of disk may read it."""
    for text in {path, path.replace("\\", "/")}:
        parts = split(text)
        yield tuple(_fold(part) for part in parts)
        yield tuple(_lookalike(part) for part in parts)


def _globs(globs: Iterable[str]) -> tuple[tuple[str, ...], ...]:
    return tuple(tuple(_fold(part) for part in split(glob)) for glob in globs)


def _too_long(path: str) -> bool:
    return len(path) > _MAX_PATH or path.count("/") + path.count("\\") > _MAX_PARTS


def secret_file(path: str) -> bool:
    """Is `path` a file that usually holds secrets, or in a folder of them (`.ssh/config`)?

    Case, Unicode spelling, invisible characters and `\\` for `/` make no difference. A name
    a Windows disk may open as another file counts too: what it opens is not known here."""
    if _too_long(path):
        return True
    for parts in _spellings(path):
        for end, name in enumerate(parts, 1):
            if windows_alias(name):
                return True
            if name not in NOT_SECRETS and any(_match(glob, parts[:end]) for glob in _SECRET):
                return True
    return False


def runs_later(path: str) -> bool:
    """Does writing `path` make code run later (git hooks, editor and agent settings, CI)?"""
    return _too_long(path) or any(
        _match(glob, parts) for parts in _spellings(path) for glob in _RUNS_LATER
    )


_SECRET = _globs(SECRET_GLOBS)
_RUNS_LATER = _globs(RUNS_LATER_GLOBS)

# ---- secrets inside text -------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    """Where a secret stands and what kind it looks like. Never the secret itself."""

    file: str
    line: int
    kind: str
    # On a line the diff takes out. It is still in the patch, so it still leaves.
    removed: bool = False

    def __str__(self) -> str:
        # A file's name may hold control characters: they must not reach a terminal.
        name = "".join(ch if ch.isprintable() else "?" for ch in self.file)
        return f"{name}:{self.line}: {self.kind}{' (on a removed line)' if self.removed else ''}"


def _start(mark: bytes, joined: bytes = rb"A-Za-z0-9+/_\-") -> bytes:
    """`mark`, where it starts a word: not inside a longer run (a hash, a path), but also
    right after an escape (`\\nAKIA`) or a `%3D`. The checks stand behind the mark, so the
    search still jumps from one mark to the next."""
    return (
        mark
        + rb"(?:(?<![" + joined + rb"]" + mark + rb")"
        + rb"|(?<=\\[nrt]" + mark + rb")|(?<=%[0-9A-Fa-f]{2}" + mark + rb"))"
    )  # fmt: skip


# Kind, and its shape. Marks that nothing else begins with are found anywhere.
_SHAPES: tuple[tuple[str, re.Pattern[bytes]], ...] = tuple(
    (kind, re.compile(shape))
    for kind, shape in (
        ("AWS access key", _start(rb"AKIA") + rb"[A-Z0-9]{16}(?![A-Za-z0-9])"),
        ("AWS access key", _start(rb"ASIA") + rb"[A-Z0-9]{16}(?![A-Za-z0-9])"),
        ("GitHub token", rb"gh[pousr]_[A-Za-z0-9]{36}"),
        ("GitHub token", rb"github_pat_[A-Za-z0-9_]{50}"),
        ("GitLab token", rb"glpat-[A-Za-z0-9_\-]{20}"),
        ("Google API key", _start(rb"AIza") + rb"[A-Za-z0-9_\-]{35}(?![A-Za-z0-9_\-])"),
        ("Google client secret", rb"GOCSPX-[A-Za-z0-9_\-]{20}"),
        ("Google access token", _start(rb"ya29\.") + rb"[A-Za-z0-9_\-]{20}"),
        ("Google refresh token", _start(rb"1//0") + rb"[A-Za-z0-9_\-]{30}"),
        ("Slack token", rb"xox[abeoprs]-(?:[0-9]-)?[A-Za-z0-9]{8,64}+-[A-Za-z0-9\-]{8}"),
        ("Slack token", rb"xapp-[0-9]-[A-Z0-9]{8,32}+-[0-9]{8}"),
        ("Slack webhook", rb"hooks\.slack\.com/services/T[A-Z0-9]{6,16}+/B[A-Z0-9]{6,16}+/\w{16}"),
        ("Stripe key", rb"[sr]k_(?:live|test)_[A-Za-z0-9]{16}"),
        ("webhook secret", _start(rb"whsec_") + rb"[A-Za-z0-9+/_\-]{24}"),
        ("Anthropic key", rb"sk-ant-[A-Za-z0-9_\-]{20}"),
        ("OpenAI key", rb"sk-(?:proj|svcacct|admin)-[A-Za-z0-9_\-]{20}"),
        ("OpenAI key", _start(rb"sk-") + rb"[A-Za-z0-9]{20}T3BlbkFJ[A-Za-z0-9]{20}"),
        ("OpenAI key", _start(rb"sk-") + rb"[A-Za-z0-9]{48}(?![A-Za-z0-9])"),
        ("npm token", rb"npm_[A-Za-z0-9]{36}"),
        ("PyPI token", rb"pypi-AgE[A-Za-z0-9_\-]{40}"),
        ("Bot RBAC token", rb"brt_(?:at|rt)_[A-Za-z0-9_\-]{40}"),
        ("JWT", _start(rb"eyJ", rb"A-Za-z0-9_\-")
         + rb"[A-Za-z0-9_\-]{8,}+\.[A-Za-z0-9_\-]{8,}+\.[A-Za-z0-9_\-]{16}"),
    )
)  # fmt: skip
_KEY_BLOCK = re.compile(rb"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_PUTTY = re.compile(rb"PuTTY-User-Key-File-[0-9]")
# What follows the first line of a real key. The line alone is in a lot of code and docs.
_KEY_BODY = re.compile(rb"[A-Za-z0-9+/]{24}")
_KEY_BODY_WITHIN = 240

# `https://name:password@host`, when the password reads as random.
_IN_ADDRESS = re.compile(rb"://[^\s/:@\"'<>]{0,64}+:([^\s/:@\"'<>]{16,200}+)@")

# A long string that could be random: no spaces, quotes, brackets or separators in it.
_LONG = re.compile(rb"[A-Za-z0-9+/_.\-$@!#%^*?~]{16,}+")
_LONGEST = 512  # anything longer is data (an image, a bundle), not a password
_BESIDE_BEFORE, _BESIDE_AFTER = 64, 32
_SECRET_WORD = re.compile(
    rb"secret|token(?!i)|passw|passphrase|credential|bearer|authorization"
    rb"|(?:api|access|private|signing|encryption|account|master)[_\- ]?key"
)
# `sha512-…`, `sha256:…`: the digest of a file, as every lock file has them.
_DIGEST_BEFORE = re.compile(rb"(?:sha\d{1,3}|md5|blake\w{1,4}|integrity|digest|checksum)\W{1,4}\Z")
_DIGEST_INSIDE = re.compile(rb"(?i)\A\W{0,4}(?:sha\d{1,3}|md5)-|\.(?:tgz|whl|zip|tar\.gz)\b")
_MADE_UP = re.compile(
    rb"(?i)example|placeholder|changeme|change-me|your[_\-]|dummy|fake|redacted|(.)\1{5}"
    rb"|0123456789|123456789|abcdefgh|/\*"
)


# Each character as its kind: lower case, upper case, digit, other sign.
_KINDS = bytes(
    ord("a") if chr(ch).islower() else ord("A") if chr(ch).isupper() else ord("0")
    if chr(ch).isdigit() else ord("$")
    for ch in range(128)
) + b"$" * 128  # fmt: skip
# A step from one kind to the next. `Aa` is none: `Word` is a capital and what follows it.
_STEPS = tuple(bytes((a, b)) for a in b"aA0$" for b in b"aA0$" if a != b and (a, b) != (65, 97))


def _random(value: bytes) -> bool:
    """Does this read as random characters rather than words? Random text changes between
    lower case, upper case, digits and signs all the time; names and paths seldom do."""
    if b"//" in value:  # the rest of a web address: a part of it must be random by itself
        return any(_random(part) for part in value.split(b"/") if part)
    core = value.translate(_KINDS, b"-_./+")
    if len(core) < 16 or len(set(value)) < 9:
        return False
    # `camelCaseNames` step more often than `names_with_2_digits`, so mixed case needs more.
    enough = 0.2 if b"a" in core and b"A" in core else 0.13
    return sum(map(core.count, _STEPS)) >= max(3, enough * len(core))


def _beside_a_word(data: bytes, low: bytes) -> Iterator[int]:
    """Where a long random string stands beside a word for a secret, on the same line."""
    for found in _LONG.finditer(data):
        start, end = found.span()
        if end - start > _LONGEST:
            continue
        value = found[0]
        if not _random(value) or _MADE_UP.search(value) or _DIGEST_INSIDE.search(value):
            continue
        before = low[max(0, start - _BESIDE_BEFORE) : start].rpartition(b"\n")[2]
        if _DIGEST_BEFORE.search(before):
            continue
        after = low[end : end + _BESIDE_AFTER].partition(b"\n")[0]
        # `pwd` is short enough to turn up inside random text, so it only counts beside it.
        beside = before + b" " + after
        if _SECRET_WORD.search(before + low[start:end] + after) or b"pwd" in beside:
            yield start


def _places(data: bytes) -> Iterator[tuple[int, str]]:
    """(offset, kind) of everything that looks like a secret."""
    for kind, shape in _SHAPES:
        for found in shape.finditer(data):
            if not _MADE_UP.search(found[0]):
                yield found.start(), kind
    for found in _KEY_BLOCK.finditer(data):
        if _KEY_BODY.search(data, found.end(), found.end() + _KEY_BODY_WITHIN):
            yield found.start(), "private key"
    for found in _PUTTY.finditer(data):
        yield found.start(), "private key"
    for found in _IN_ADDRESS.finditer(data):
        if _random(found[1]) and not _MADE_UP.search(found[1]):
            yield found.start(), "password in a web address"
    for start in _beside_a_word(data, data.lower()):
        yield start, "long random string beside a secret word"


def _lines_found(data: bytes) -> list[tuple[int, str]]:
    """(index of the line from 0, kind), in order. A line whose kind is known is not
    named a second time for being random too."""
    ends = [found.start() for found in re.finditer(rb"\n", data)]
    found = {(bisect_right(ends, at - 1), kind) for at, kind in _places(data)}
    known = {line for line, kind in found if not kind.startswith("long random")}
    return sorted(
        (line, kind) for line, kind in found if line not in known or not kind.startswith("long")
    )


def _bytes(text: str) -> bytes:
    return text.encode("utf-8", errors="replace")


# Text saved as UTF-16, as older PowerShell does: a zero byte beside every letter.
_WIDE = re.compile(rb"(?:[\t\n\r -~]\0){4,}[\t\n\r -~]?")


def find_secrets(text: str, name: str) -> list[Finding]:
    """Every line of `text` that holds something shaped like a secret, as file `name`."""
    data = _WIDE.sub(lambda m: m[0][::2], _bytes(text))
    return [Finding(name, line + 1, kind) for line, kind in _lines_found(data)]


# ---- in a diff -----------------------------------------------------------------------

_HUNK = re.compile(rb"@@ -\d{1,9}(?:,(\d{1,9}))? \+(\d{1,9})(?:,(\d{1,9}))? @@")
_ESCAPED = re.compile(rb'\\([0-7]{3}|[abfnrtv"\\])')
_ESCAPES = dict(zip(b'abfnrtv"\\', b'\a\b\f\n\r\t\v"\\', strict=True))


def _diff_name(raw: bytes) -> str:
    """The file a `---` or `+++` line names, without git's `a/`, `b/` and quoting."""
    raw = raw.rstrip(b"\r")
    if raw.startswith(b'"'):
        raw = _ESCAPED.sub(
            lambda m: bytes([int(m[1], 8) & 255 if len(m[1]) == 3 else _ESCAPES[m[1][0]]]),
            raw[1:].rpartition(b'"')[0],
        )
    else:
        raw = raw.partition(b"\t")[0]
    if raw[:2] in (b"a/", b"b/"):
        raw = raw[2:]
    return raw.decode("utf-8", errors="replace")


def find_secrets_in_diff(patch: str, name: str = "the patch") -> list[Finding]:
    """Every line of a unified diff that holds something shaped like a secret, by the file
    and line it has in the new file.

    Added and context lines both count: both are in the patch. So do removed ones: the
    finding says `removed`, and its line is where the text stood in the new file. Lines
    outside a hunk (a commit message, git's own headers) are read too, under `name` and the
    line of the patch itself, so nothing in the text goes unread."""
    # What each side of the change reads as, without the marks, and where each line is.
    new: list[bytes] = []
    new_at: list[tuple[str, int]] = []
    old: list[bytes] = []
    old_at: list[tuple[str, int]] = []
    before = file = name
    left_old = left_new = line = 0
    for number, raw in enumerate(_bytes(patch).split(b"\n"), 1):
        if left_old > 0 or left_new > 0:
            mark, body = raw[:1], raw[1:]
            if mark == b"\\":  # "\ No newline at end of file"
                continue
            if mark == b"-":
                old.append(body)
                old_at.append((file, line))
                left_old -= 1
                continue
            if mark in (b"+", b" ", b"", b"\r"):
                new.append(body)
                new_at.append((file, line))
                line += 1
                left_new -= 1
                left_old -= mark != b"+"
                continue
            left_old = left_new = 0  # not a hunk after all: read as text below
        hunk = _HUNK.match(raw)
        if hunk:
            left_old = 1 if hunk[1] is None else int(hunk[1])
            left_new = 1 if hunk[3] is None else int(hunk[3])
            line = int(hunk[2])
            # A gap between hunks, so two lines that are apart are not read together.
            old.append(b"")
            old_at.append((file, line))
        elif raw.startswith(b"--- "):
            before = _diff_name(raw[4:])
        elif raw.startswith(b"+++ "):
            file = _diff_name(raw[4:])
            file = before if file == "/dev/null" else file
        elif raw.startswith(b"diff "):
            before = file = name
        new.append(raw)  # also what follows the second @@: a line of the file
        new_at.append((name, number))
    found = [Finding(*new_at[at], kind) for at, kind in _lines_found(b"\n".join(new))]
    found += [
        Finding(*old_at[at], kind, removed=True) for at, kind in _lines_found(b"\n".join(old))
    ]
    return found
