"""What travels in a handoff of code: one JSON text, read as if an enemy had written it.

`patch` is what `git diff --binary` writes. Going out it starts from the commit `base`, and new
files that were never added to git travel whole in `untracked`. `tree` is git's id of the whole
state that base, patch and new files make. Coming back, the patch starts from what was sent
(`over` is that `tree`), so it fits the sender's own folder, where the unfinished work still is.

`load` accepts only what `dump` can write. The patch is read here line by line before git sees
it: ordinary files only, no renames or copies, each file once, names that `paths.py` lets
through, and packed parts that say truthfully how big they are and stay small. What git then
makes of it must be `tree`, and may touch no other file (`worktree.py`).
"""

import base64
import binascii
import hashlib
import json
import re
import secrets
import zlib
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field, fields
from typing import Any

from ..secretfiles import Finding, find_secrets, find_secrets_in_diff
from . import paths

VERSION = 1
MAX_BYTES = 5 * 1024 * 1024
MAX_FILES = 1000
# What the packed (binary) parts of a patch may unpack to, all together.
MAX_UNPACKED = 32 * 1024 * 1024
MAX_TEXT, MAX_OUTPUT, MAX_COMMAND = 64 * 1024, 16 * 1024, 1000
FILE_MODES = frozenset({"100644", "100755"})
_COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_SALT = re.compile(r"[0-9a-f]{32}\Z")


class BadBundle(ValueError):
    """Not used. `problems` names each file and why, in words that are safe to print."""

    def __init__(self, *problems: str):
        self.problems = [_line(p) for p in problems]
        super().__init__("; ".join(self.problems[:5]))


def _line(text: str) -> str:
    return "".join(ch if ch.isprintable() else "?" for ch in text)[:400]


# ---- the patch, read line by line --------------------------------------------------------


@dataclass
class Change:
    path: str
    what: str = "changed"  # or "added", "removed"
    plus: int = 0
    minus: int = 0
    binary: bool = False
    # The unpacked binary parts, new and old: a secret can be in either.
    packed: list[bytes] = field(default_factory=list, repr=False)


_HUNK = re.compile(rb"@@ -\d{1,9}(?:,(\d{1,9}))? \+\d{1,9}(?:,(\d{1,9}))? @@(?: .*)?\Z", re.DOTALL)
_INDEX = re.compile(rb"index [0-9a-f]{4,64}\.\.[0-9a-f]{4,64}(?: (\d{6}))?\Z")
_MODE = re.compile(rb"(old mode|new mode|new file mode|deleted file mode) (\d{6})\Z")
_PACKED = re.compile(rb"(literal|delta) (\d{1,10})\Z")
_KINDS = {b"120000": "a link to another file", b"160000": "another repository (a submodule)"}


def _number(data: bytes, at: int) -> tuple[int, int]:
    """One of git's variable-length numbers, and where the next one starts."""
    value = shift = 0
    while at < len(data) and shift < 64:
        byte = data[at]
        value |= (byte & 0x7F) << shift
        at, shift = at + 1, shift + 7
        if not byte & 0x80:
            return value, at
    raise BadBundle("the patch has a damaged binary part")


class _Reader:
    def __init__(self, patch: bytes):
        self.lines = patch.split(b"\n")
        if self.lines.pop() != b"":
            raise BadBundle("the patch is cut short")
        self.at = 0
        self.unpacked = 0

    def peek(self) -> bytes | None:
        return self.lines[self.at] if self.at < len(self.lines) else None

    def next(self) -> bytes:
        line = self.peek()
        if line is None:
            raise BadBundle("the patch is cut short")
        self.at += 1
        return line

    def read(self) -> list[Change]:
        found: list[Change] = []
        while self.peek() is not None:
            if len(found) >= MAX_FILES:
                raise BadBundle(f"more than {MAX_FILES} files")
            found.append(self._file())
        return found

    def _name(self) -> str:
        line = self.next()
        names = line.removeprefix(b"diff --git ")
        half = len(names) // 2
        one, other = names[:half], names[half + 1 :]
        same = one[:2] == b"a/" and other[:2] == b"b/" and one[2:] == other[2:]
        if names == line or not same or names[half : half + 1] != b" ":
            # A rename, or a name that git has to write in quotes.
            raise BadBundle("the patch has a rename, or a file name that a handoff cannot hold")
        try:
            return one[2:].decode("utf-8")
        except UnicodeDecodeError:
            raise BadBundle("the patch has a file name that is not text") from None

    def _file(self) -> Change:
        change = Change(self._name())
        while (line := self.peek()) is not None:
            mode, index = _MODE.match(line), _INDEX.match(line)
            if mode is None and index is None:
                break
            if mode and mode[1] in (b"new file mode", b"deleted file mode"):
                change.what = "added" if mode[1] == b"new file mode" else "removed"
            value = mode[2] if mode else index[1] if index else None
            if value is not None and value.decode() not in FILE_MODES:
                raise BadBundle(f"{change.path}: {_KINDS.get(value, 'not an ordinary file')}")
            self.next()
        if line is not None and line.startswith(b"--- "):
            self._text(change)
        elif line == b"GIT binary patch":
            self.next()
            change.binary = True
            self._binary(change)
        after = self.peek()
        if after is not None and not after.startswith(b"diff --git "):
            raise BadBundle(f"{change.path}: the patch has a part that a handoff cannot hold")
        return change

    def _text(self, change: Change) -> None:
        name = change.path.encode()
        for mark, side, gone in ((b"--- ", b"a/", "added"), (b"+++ ", b"b/", "removed")):
            want = mark + (b"/dev/null" if change.what == gone else side + name)
            if self.next() not in (want, want + b"\t"):
                raise BadBundle(f"{change.path}: the patch names two different files")
        damaged = BadBundle(f"{change.path}: the patch is damaged")
        while (line := self.peek()) is not None and (hunk := _HUNK.match(line)):
            self.next()
            old = 1 if hunk[1] is None else int(hunk[1])
            new = 1 if hunk[2] is None else int(hunk[2])
            while old > 0 or new > 0:
                mark = self.next()[:1]
                if mark == b"+":
                    new, change.plus = new - 1, change.plus + 1
                elif mark == b"-":
                    old, change.minus = old - 1, change.minus + 1
                elif mark == b" ":
                    old, new = old - 1, new - 1
                elif mark != b"\\":
                    raise damaged
            if old < 0 or new < 0:
                raise damaged
            if (self.peek() or b"").startswith(b"\\ "):  # no newline at the end of the file
                self.next()

    def _binary(self, change: Change) -> None:
        for _side in ("new", "old"):
            head = _PACKED.match(self.peek() or b"")
            if head is None:
                raise BadBundle(f"{change.path}: the patch is damaged")
            self.next()
            change.packed.append(self._unpack(change.path, head[1], int(head[2])))

    def _unpack(self, path: str, kind: bytes, size: int) -> bytes:
        damaged = BadBundle(f"{path}: the patch has a damaged binary part")
        self._count(path, size)
        raw = bytearray()
        while line := self.next():
            length = line[0] - 64 if line[0] <= 90 else line[0] - 70
            try:
                part = base64.b85decode(line[1:])
            except ValueError:
                raise damaged from None
            if not 1 <= length <= 52 or not length <= len(part) < length + 4:
                raise damaged
            raw += part[:length]
        try:
            # One byte more than it says, and no further: a lie about the size shows at once.
            data = zlib.decompressobj().decompress(bytes(raw), size + 1)
        except zlib.error:
            raise damaged from None
        if len(data) != size:
            raise damaged
        if kind == b"delta":
            _before, at = _number(data, 0)
            self._count(path, _number(data, at)[0])
        return data

    def _count(self, path: str, size: int) -> None:
        self.unpacked += size
        if self.unpacked > MAX_UNPACKED:
            limit = MAX_UNPACKED // (1024 * 1024)
            raise BadBundle(f"{path}: the binary parts unpack to more than {limit} MB")


def read_patch(patch: bytes) -> list[Change]:
    """Every file in the patch. BadBundle for anything but `git diff --binary --no-renames`."""
    return _Reader(patch).read() if patch else []


# ---- the bundle --------------------------------------------------------------------------

READ, EDIT = "read", "edit"


@dataclass(frozen=True)
class Untracked:
    path: str
    mode: str
    content: bytes = field(repr=False)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.content).hexdigest()


@dataclass(frozen=True)
class Bundle:
    base: str
    tree: str
    patch: bytes = field(repr=False)
    untracked: tuple[Untracked, ...] = ()
    title: str = ""
    brief: str = ""
    notes: str = ""
    # {command, exit?, output?, when?}: what they last ran, as they say it.
    tests: dict[str, Any] | None = None
    may: str = EDIT
    # On the way back: the `tree` that was sent, and the files they say they changed.
    over: str | None = None
    claimed: tuple[str, ...] | None = None
    # So that the check code, which the website sees, lets nobody test a guess.
    salt: str = field(default_factory=lambda: secrets.token_hex(16))
    v: int = VERSION

    @property
    def patch_sha256(self) -> str:
        return hashlib.sha256(self.patch).hexdigest()

    def changes(self) -> list[Change]:
        """Every file in it: the patch's, then the new files that travel whole."""
        return read_patch(self.patch) + [
            Change(u.path, "added", u.content.count(b"\n")) for u in self.untracked
        ]


def dump(bundle: Bundle) -> str:
    """The one text of a bundle: ASCII, so it can be cut anywhere."""
    data = {f.name: getattr(bundle, f.name) for f in fields(bundle)}
    data["patch"] = bundle.patch.decode("utf-8", "surrogateescape")
    data["patch_sha256"] = bundle.patch_sha256
    data["untracked"] = [
        {"path": u.path, "mode": u.mode, "sha256": u.sha256,
         "content": base64.b64encode(u.content).decode()}
        for u in bundle.untracked
    ]  # fmt: skip
    text = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    if len(text) > MAX_BYTES:
        size, most = len(text) / 1048576, MAX_BYTES // 1048576
        raise BadBundle(f"it is {size:.1f} MB, and a handoff holds {most} MB")
    return text


def check_code(text: str) -> str:
    """Twelve signs for this very bundle: shown here, and on the page where it is approved."""
    said = hashlib.sha256(text.encode()).hexdigest()[:12]
    return "-".join(said[i : i + 4] for i in range(0, 12, 4))


def refusals(
    found: Iterable[Change], allowed: Collection[str] = (), secret: Collection[str] = ()
) -> list[str]:
    """Each file that may not be in a handoff, with the reason."""
    names = [change.path for change in found]
    out = [f"{name}: {why}" for name in names if (why := paths.refused(name, allowed, secret))]
    out += [f"{name}: named twice, or two names for one file" for name in paths.twice(names)]
    if len(names) > MAX_FILES:
        out.append(f"more than {MAX_FILES} files")
    return out


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a field is there twice")
    return out


def _tests_ok(tests: Any) -> bool:
    if tests is None:
        return True
    if not isinstance(tests, dict) or not {"command"} <= set(tests) <= {
        "command", "exit", "output", "when",
    }:  # fmt: skip
        return False
    command, output = tests["command"], tests.get("output", "")
    code, when = tests.get("exit"), tests.get("when")
    return (
        isinstance(command, str) and len(command) <= MAX_COMMAND
        and isinstance(output, str) and len(output) <= MAX_OUTPUT
        and (code is None or (type(code) is int and abs(code) < 2**32))
        and (when is None or (type(when) is int and 0 <= when < 2**40))
    )  # fmt: skip


_PARTS = frozenset({f.name for f in fields(Bundle)} | {"patch_sha256"})


def _fits(data: dict[str, Any], back: bool) -> bool:
    """Has it the parts a handoff has, each of its kind and size?"""
    if set(data) != _PARTS:
        return False

    def said(name: str, shape: re.Pattern[str]) -> bool:
        return isinstance(data[name], str) and bool(shape.match(data[name]))

    claimed = data["claimed"]
    return (
        all(isinstance(data[t], str) and len(data[t]) <= MAX_TEXT
            for t in ("title", "brief", "notes"))
        and said("base", _COMMIT) and said("tree", _COMMIT)
        and said("patch_sha256", _SHA256) and said("salt", _SALT)
        and isinstance(data["patch"], str) and data["may"] in (READ, EDIT)
        and isinstance(data["untracked"], list) and len(data["untracked"]) <= MAX_FILES
        and _tests_ok(data["tests"])
        and (said("over", _COMMIT) if back else data["over"] is None and claimed is None)
        and (claimed is None or (
            isinstance(claimed, list) and len(claimed) <= MAX_FILES
            and all(isinstance(c, str) and len(c) <= paths.MAX_PATH for c in claimed)))
    )  # fmt: skip


def _untracked(row: Any) -> Untracked:
    ordinary = (
        isinstance(row, dict) and set(row) == {"path", "mode", "sha256", "content"}
        and all(isinstance(v, str) for v in row.values()) and row["mode"] in FILE_MODES
    )  # fmt: skip
    if not ordinary:
        raise BadBundle("one of its new files is not an ordinary file")
    try:
        found = Untracked(row["path"], row["mode"], base64.b64decode(row["content"], validate=True))
    except (binascii.Error, ValueError):
        raise BadBundle(f"{row['path']}: damaged") from None
    if found.sha256 != row["sha256"]:
        raise BadBundle(f"{row['path']}: not the file its hash is of")
    return found


def load(
    text: str, *, back: bool = False, allowed: Collection[str] = (), secret: Collection[str] = ()
) -> Bundle:
    """The bundle in `text`, or BadBundle. All of it is checked before any of it is used."""
    if len(text) > MAX_BYTES:
        raise BadBundle(f"larger than {MAX_BYTES // 1048576} MB")
    try:
        data = json.loads(text, object_pairs_hook=_once)
    except (ValueError, RecursionError):
        raise BadBundle("it cannot be read") from None
    if not isinstance(data, dict):
        raise BadBundle("it cannot be read")
    if type(data.get("v")) is not int or data["v"] != VERSION:
        raise BadBundle("it was made by another version of botrbac: update it on both computers")
    if not _fits(data, back):
        raise BadBundle("it does not have the parts a handoff has")
    said = data.pop("patch_sha256")
    try:
        data["patch"] = data["patch"].encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        raise BadBundle("the patch is not text") from None
    data["untracked"] = tuple(_untracked(row) for row in data["untracked"])
    if data["claimed"] is not None:
        data["claimed"] = tuple(data["claimed"])
    bundle = Bundle(**data)
    if bundle.patch_sha256 != said:
        raise BadBundle("the patch is not the one its hash is of: it was changed on the way")
    problems = refusals(bundle.changes(), allowed, secret)
    if problems:
        raise BadBundle(*problems)
    return bundle


# ---- secrets -----------------------------------------------------------------------------


def find(bundle: Bundle, secret: Collection[str] = ()) -> list[Finding]:
    """Everything shaped like a key or token, wherever it is in the bundle: added, removed and
    unchanged lines of the diff, new files, binary parts, the brief, notes and test output.
    `secret`: the exact files whose contents a person let through. The brief, the note and the
    test output are not files, so nothing lets those through."""
    found = find_secrets_in_diff(bundle.patch.decode("utf-8", "surrogateescape"))
    for change in read_patch(bundle.patch):
        for data in change.packed:
            found += find_secrets(data.decode("utf-8", "surrogateescape"), change.path)
    for new in bundle.untracked:
        found += find_secrets(new.content.decode("utf-8", "surrogateescape"), new.path)
    found = [f for f in found if f.file not in secret]
    tests = bundle.tests or {}
    for name, text in (
        ("the title", bundle.title), ("the brief", bundle.brief), ("the note", bundle.notes),
        ("the test command", tests.get("command", "")),
        ("the test output", tests.get("output", "")),
        ("the claimed files", "\n".join(bundle.claimed or ())),
    ):  # fmt: skip
        found += find_secrets(text, name)
    return list(dict.fromkeys(found))
