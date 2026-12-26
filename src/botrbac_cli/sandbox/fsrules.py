"""File rules for the sandbox VM (prototype): which paths an agent may see, read and change.

A rule is one line, in the same list as a role's tool patterns:

- `fs/read:<glob>`   read and list matching paths
- `fs/write:<glob>`  read and change them (create, edit, rename, delete)
- `fs/deny:<glob>`   hidden, whatever else matches: the agent is told the path does not exist
- `fs/mark:<glob>`   grants nothing; once the agent reads a matching file, the sandbox's network
  narrows to the `net/allow-marked` hosts (`marks.py`)

Globs are relative to the shared folder, with `/` between parts: `**` is any number of parts
(none included, so `src/**` matches `src` too), `*` and `?` stay inside one part. There is no
implicit "at any depth": write `**/.env`, not `.env`. Anything no rule matches is hidden.

A path under a denied folder is denied. A folder no rule matches is still listed when a rule
could match something inside it (`fs/read:docs/api/**` shows `docs`, holding only `api`).

`fs/deny` globs ignore case and Unicode normalization, because the shared folder may live on a
macOS or Windows disk where `.ENV` opens `.env`. Allow globs do not, which only ever refuses more.

Built-in rules no rules file can switch off (they fold case and Unicode like `fs/deny`):

- names a Windows disk can read as another file are hidden (`WINDOWS_ALIAS`);
- paths that make code run later, on the person's computer, are read-only even under `fs/write`
  (`PROTECTED`: git hooks and config, editor and agent settings, CI workflows, `.envrc`, ...);
- common secret files are hidden (`SECRETS`: `.env`, private keys, `.netrc`, `.ssh`-style
  folders). This one alone can be lifted for chosen paths with `fs/allow-secret:<glob>`, which
  grants nothing by itself: the path still needs an `fs/read` or `fs/write` rule.

Pure Python, no FUSE: `policyfs` enforces these rules on every file operation.
"""

import enum
import fnmatch
import functools
import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

PREFIX = "fs/"
NET_PREFIX = "net/"  # network rules share the rules file
KINDS = ("read", "write", "deny", "allow-secret", "mark")
# Folded so that another spelling of the name is still hidden, lifted or marked.
_FOLDED_KINDS = ("deny", "allow-secret", "mark")
# Anything that looks like it was meant as a file rule (`FS/deny:`, `fs:read`, `fs\write`)
# must parse: a mistyped `fs/deny` dropped without a word would leave the file readable.
_LOOKS_LIKE_RULE = re.compile(r"(?i)^fs\s*[/:\\]")
# A name a Windows disk can resolve to another file: a trailing dot or space (`.env.`), an
# 8.3 short name (`ENV~1`), or a `:` stream (`.env:$DATA`). The folder may live on such a disk,
# so these names are always hidden: otherwise they could open a file an fs/deny rule hides.
_WINDOWS_ALIAS = re.compile(r"(?i)(?:[. ]$|:|^[^.~]{0,6}~\d{1,6}(?:\.[^.]{0,3})?$)")


class RuleError(ValueError):
    """A file rule that does not follow the grammar above."""


class Access(enum.IntEnum):
    NONE = 0
    READ = 1
    WRITE = 2


def _norm(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _fold(text: str) -> str:
    return _norm(text).casefold()


def split(path: str) -> tuple[str, ...]:
    """'a/b/c' -> ('a', 'b', 'c'); '' and '/' are the shared folder itself."""
    return tuple(part for part in path.strip("/").split("/") if part and part != ".")


def _parse_glob(glob: str) -> tuple[str, ...]:
    text = glob.strip()
    if text.startswith("./"):
        text = text[2:]
    if not text:
        raise RuleError("a file rule needs a path, e.g. fs/read:src/**")
    if text.startswith("/") or text.startswith("~"):
        raise RuleError(f"{glob!r}: paths are relative to the shared folder (no leading / or ~)")
    parts = split(text)
    if any(part == ".." for part in parts):
        raise RuleError(f"{glob!r}: '..' is not allowed in a file rule")
    for part in parts:
        if "**" in part and part != "**":
            raise RuleError(f"{glob!r}: '**' must be a whole path part, as in src/**/test")
    return parts


@functools.lru_cache(maxsize=65536)
def _match(pattern: tuple[str, ...], path: tuple[str, ...]) -> bool:
    """Does the whole of `path` match `pattern`?"""
    if not pattern:
        return not path
    head, rest = pattern[0], pattern[1:]
    if head == "**":
        return any(_match(rest, path[i:]) for i in range(len(path) + 1))
    return bool(path) and fnmatch.fnmatchcase(path[0], head) and _match(rest, path[1:])


@functools.lru_cache(maxsize=65536)
def _could_contain(pattern: tuple[str, ...], path: tuple[str, ...]) -> bool:
    """Could `pattern` match something strictly inside the folder `path`?"""
    if not pattern:
        return False
    head, rest = pattern[0], pattern[1:]
    if head == "**":
        return True
    if not path:
        return True
    return fnmatch.fnmatchcase(path[0], head) and _could_contain(rest, path[1:])


@dataclass(frozen=True)
class Rule:
    kind: str
    glob: tuple[str, ...]
    note: str = ""  # set on the built-in rule below, which no rules file holds

    @property
    def text(self) -> str:
        return self.note or f"{PREFIX}{self.kind}:{'/'.join(self.glob)}"


WINDOWS_ALIAS = Rule(
    "deny", (), "the built-in rule for names a Windows disk can read as another file"
)


def _builtin(kind: str, globs: Iterable[str], what: str) -> tuple[Rule, ...]:
    return tuple(
        Rule(kind, tuple(_fold(p) for p in _parse_glob(g)), f"the built-in rule {what} ({g})")
        for g in globs
    )


# Read-only whatever the rules say: files and folders that make code run later, outside the
# sandbox, when the person runs git, opens the folder in an editor or agent, pushes, or `cd`s
# into it. The match is on the path itself; `/**` covers a folder and everything in it.
PROTECTED = _builtin(
    "protect",
    [
        # Git: hooks, and config (core.hooksPath, core.fsmonitor, filter and diff drivers,
        # aliases), also for submodules (.git/modules/...) and worktrees.
        "**/.git/hooks/**",
        "**/.git/config",
        "**/.git/config.worktree",
        "**/.git/modules/**/hooks/**",
        "**/.git/modules/**/config",
        "**/.git/modules/**/config.worktree",
        "**/.git/worktrees/*/config.worktree",
        # `commondir` names the folder git then takes config and hooks from (audit 2026-12-17).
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
        # and Cursor files as `protect.py` guards them in Terminal (audit 2026-12-11).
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
        # CI, git hook managers and shell hooks.
        "**/.github/workflows/**",
        "**/.gitlab-ci.yml",
        "**/.circleci/**",
        "**/.envrc",
        "**/mise.toml",
        "**/.mise.toml",
        "**/.husky/**",
        "**/.githooks/**",  # the usual core.hooksPath
        "**/.pre-commit-config.yaml",
        "**/lefthook.yml",
        "**/.lefthook.yml",
        "**/lefthook-local.yml",
        "**/.lefthook-local.yml",
    ],
    "for files that run code later",
)

# Hidden unless an `fs/allow-secret` rule names the path. Matched on the path and every folder
# above it, like `fs/deny`, so everything inside `.ssh` is hidden too.
SECRETS = _builtin(
    "deny",
    [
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
    ],
    "for secrets",
)
# Templates that hold no secrets by convention.
_NOT_SECRETS = frozenset({".env.example", ".env.sample", ".env.template"})


def windows_alias(name: str) -> bool:
    """Could a Windows disk open another file under this name?"""
    return name not in (".", "..") and bool(_WINDOWS_ALIAS.search(name))


# Decisions remembered per FileRules object (about 400 bytes each); past this many the memory
# starts again.
DECISION_CACHE_LIMIT = 100_000
_UNKNOWN = object()


def _decision[R](method: Callable[["FileRules", Any], R]) -> Callable[["FileRules", Any], R]:
    """Remember what `method` said for each path, on this FileRules object only.

    The filesystem asks the same questions about the same paths over and over (`git status`
    looks up every file, a listing checks every name). A FileRules object never changes, and a
    changed rules file makes a new one, so the memory is keyed by (rules object, method, path
    parts) and a narrowed rule can never be answered from an older decision.
    """
    name = method.__name__

    @functools.wraps(method)
    def cached(self: "FileRules", path: Any) -> R:
        key = (name, split(path) if isinstance(path, str) else tuple(path))
        memo = self._memo
        try:
            return memo[key]
        except KeyError:
            pass
        result = method(self, path)
        if len(memo) >= DECISION_CACHE_LIMIT:
            memo.clear()
        memo[key] = result
        return result

    return cached


@dataclass(frozen=True)
class FileRules:
    rules: tuple[Rule, ...] = ()
    # The decisions `_decision` remembers; not part of what the rules are.
    _memo: dict[tuple[str, tuple[str, ...]], Any] = field(
        default_factory=dict, init=False, repr=False, compare=False, hash=False
    )

    @classmethod
    def parse(cls, lines: Iterable[str], *, strict: bool = False) -> "FileRules":
        """Read `fs/` rules from a list of patterns or lines.

        Blank lines and `#` comments are skipped. With `strict` (a rules file) every other line
        must be a file rule. Without it (a role, which also holds tool patterns) other lines are
        ignored, but one that looks like a file rule must still be a valid one.
        """
        out: list[Rule] = []
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if not line.startswith(PREFIX):
                if line.startswith(NET_PREFIX):
                    continue  # a network rule: `netrules` reads (and checks) those
                if strict or _LOOKS_LIKE_RULE.match(line):
                    raise RuleError(
                        f"{line!r} is not a file rule: use fs/read:<glob>, fs/write:<glob> "
                        "or fs/deny:<glob> (lower case)"
                    )
                continue
            kind, sep, glob = line[len(PREFIX) :].partition(":")
            if not sep or kind not in KINDS:
                raise RuleError(
                    f"{line!r}: use fs/read:<glob>, fs/write:<glob>, fs/deny:<glob>, "
                    "fs/allow-secret:<glob> or fs/mark:<glob>"
                )
            parts = _parse_glob(glob)
            if kind in _FOLDED_KINDS:
                parts = tuple(_fold(p) for p in parts)
            else:
                parts = tuple(_norm(p) for p in parts)
            out.append(Rule(kind, parts))
        return cls(tuple(out))

    @classmethod
    def from_text(cls, text: str) -> "FileRules":
        """A rules file: every line that is not blank or a comment must be a file rule."""
        return cls.parse(text.splitlines(), strict=True)

    @_decision
    def denied(self, path: str | tuple[str, ...]) -> Rule | None:
        """The deny rule that hides `path` or a folder above it (the highest one), if any."""
        parts = split(path) if isinstance(path, str) else path
        # The kernel looks up the folder above first, so its answer is usually remembered
        # (`_decision`): then only the full path is left to match. Otherwise every level is.
        if not parts:
            return None
        above = self._memo.get(("denied", parts[:-1]), _UNKNOWN)
        if above is not _UNKNOWN and above is not None:
            return above
        folded = tuple(_fold(p) for p in parts)
        for end in range(len(parts) if above is None else 1, len(parts) + 1):
            if windows_alias(parts[end - 1]):
                return WINDOWS_ALIAS
            for rule in self.rules:
                if rule.kind == "deny" and _match(rule.glob, folded[:end]):
                    return rule
            found = self._secret(folded[:end])
            if found:
                return found
        return None

    def _secret(self, folded: tuple[str, ...]) -> Rule | None:
        """The built-in secrets rule hiding exactly this (folded) path, unless lifted."""
        if folded[-1] in _NOT_SECRETS:
            return None
        rule = next((r for r in SECRETS if _match(r.glob, folded)), None)
        if rule is None:
            return None
        for lift in self.rules:
            if lift.kind == "allow-secret" and _match(lift.glob, folded):
                return None
        return rule

    def protected(self, path: str | tuple[str, ...]) -> Rule | None:
        """The built-in rule keeping `path` read-only (it makes code run later), if any."""
        parts = split(path) if isinstance(path, str) else path
        if not parts:
            return None
        folded = tuple(_fold(p) for p in parts)
        return next((r for r in PROTECTED if _match(r.glob, folded)), None)

    @property
    def has_marks(self) -> bool:
        return any(rule.kind == "mark" for rule in self.rules)

    @_decision
    def marked(self, path: str | tuple[str, ...]) -> Rule | None:
        """The `fs/mark` rule naming `path` or a folder above it, if any."""
        parts = split(path) if isinstance(path, str) else path
        folded = tuple(_fold(p) for p in parts)
        for end in range(1, len(folded) + 1):
            for rule in self.rules:
                if rule.kind == "mark" and _match(rule.glob, folded[:end]):
                    return rule
        return None

    @_decision
    def access(self, path: str | tuple[str, ...]) -> Access:
        """What the agent may do with `path` itself (a folder's contents are checked one by one)."""
        parts = split(path) if isinstance(path, str) else path
        if self.denied(parts):
            return Access.NONE
        normed = tuple(_norm(p) for p in parts)
        best = Access.NONE
        for rule in self.rules:
            if rule.kind not in ("read", "write") or not _match(rule.glob, normed):
                continue
            if rule.kind == "write":
                best = Access.WRITE
                break
            best = Access.READ
        if best is Access.WRITE and self.protected(parts):
            return Access.READ
        return best

    @_decision
    def visible(self, path: str | tuple[str, ...]) -> bool:
        """Is `path` shown at all: readable itself, or a folder on the way to something readable?"""
        parts = split(path) if isinstance(path, str) else path
        if not parts:
            return True
        if self.denied(parts):
            return False
        if self.access(parts) > Access.NONE:
            return True
        return self.leads_somewhere(parts)

    def leads_somewhere(self, parts: tuple[str, ...]) -> bool:
        normed = tuple(_norm(p) for p in parts)
        return any(
            rule.kind in ("read", "write") and _could_contain(rule.glob, normed)
            for rule in self.rules
        )

    @_decision
    def explain(self, path: str) -> str:
        """One line for people: what the agent may do with `path`, and which rule says so."""
        parts = split(path)
        rule = self.denied(parts)
        if rule:
            return f"hidden by {rule.text}"
        level = self.access(parts)
        if level is Access.NONE:
            if parts and self.leads_somewhere(parts):
                return "listed (a folder on the way to allowed paths), not readable itself"
            return "hidden: no fs/read or fs/write rule matches" if parts else "the shared folder"
        normed = tuple(_norm(p) for p in parts)
        guard = self.protected(parts)
        if guard:
            writer = next(
                (r for r in self.rules if r.kind == "write" and _match(r.glob, normed)), None
            )
            if writer:
                return f"protected by {guard.text}; {writer.text} does not apply"
        kind = "write" if level is Access.WRITE else "read"
        match = next(r for r in self.rules if r.kind == kind and _match(r.glob, normed))
        return f"{kind} by {match.text}"
