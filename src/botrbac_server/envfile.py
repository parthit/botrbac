"""Secrets for a self-hosted copy and the env file they are kept in.

What `scripts/make_secrets.py` and `botrbac serve --init` share: making SESSION_SECRET,
ENCRYPTION_KEY, CRON_SECRET and a VAPID pair, and writing them into an env file without ever
showing them or replacing a value that is already there.
"""

import contextlib
import os
import re
import secrets
import stat
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet

from .webpush import make_vapid_keys

VAPID_NAMES = ("VAPID_PUBLIC_KEY", "VAPID_PRIVATE_KEY")


def new_secrets() -> dict[str, str]:
    """SESSION_SECRET and ENCRYPTION_KEY, the two a server cannot start without."""
    return {
        "SESSION_SECRET": secrets.token_urlsafe(48),
        "ENCRYPTION_KEY": Fernet.generate_key().decode(),
    }


def new_cron() -> dict[str, str]:
    """CRON_SECRET, which Vercel sends with the daily clean-up cron."""
    return {"CRON_SECRET": secrets.token_hex(32)}


def new_vapid() -> dict[str, str]:
    """A VAPID key pair for browser push notifications."""
    public, private = make_vapid_keys()
    return dict(zip(VAPID_NAMES, (public, private), strict=True))


def is_set(path: Path, name: str) -> bool:
    """Whether the env file at `path` gives `name` a value."""
    if not path.exists():
        return False
    pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(name)}\s*=(.*)\Z")
    return any(
        (found := pattern.match(line)) and has_value(found.group(1))
        for line in path.read_text(encoding="utf-8").splitlines()
    )


def has_value(raw: str) -> bool:
    """Whether the text after `NAME=` sets something: not empty, not only quotes, and
    not only an inline comment (`NAME= # fill me`)."""
    value = raw.strip()
    if value.startswith("#"):
        return False
    return bool(value.strip("'\""))


def read_own_file(path: Path, *, private: bool = False, tighten: bool = False) -> str | None:
    """The text of the env file at `path`, or None when there is none.

    ValueError (saying why) when it is a link, not a regular file, or, where the system has
    owners, not owned by whoever runs this; with `private`, also when someone else can
    write to it. A `.env` link someone planted in a folder must not make `--init` chmod and
    append secrets to the file it points at (a shell or ssh config), and a `.env` someone
    else controls must not choose the admin. The checks (and, with `tighten`, the chmod to
    0600) are made on one handle opened without following links, so the file cannot be
    swapped between the check and the use. Where the system has no owners or Unix modes
    (Windows), only the link and regular-file checks are made."""
    if os.path.islink(path):
        raise ValueError("it is a symbolic link")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"it cannot be opened ({exc.strerror or type(exc).__name__})") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("it is not a regular file")
        getuid = getattr(os, "getuid", None)
        if getuid is not None:
            if info.st_uid != getuid():
                raise ValueError("it belongs to another user")
            if private and info.st_mode & 0o022:
                raise ValueError("other users can change it")
        if tighten and hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        chunks = []
        while chunk := os.read(fd, 65536):
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks).decode("utf-8")


def check_env_target(path: Path) -> None:
    """ValueError when `write_env` would refuse `path` (see `read_own_file`)."""
    try:
        read_own_file(path)
    except ValueError as why:
        raise ValueError(f"{path}: {why}") from None


def write_env(path: Path, values: dict[str, str]) -> dict[str, str]:
    """Set each name in the env file at `path` unless it already has a value there.
    Returns {name: "written" | "kept"}. A line `NAME=` or `export NAME=` that is empty
    (or holds only a comment) is filled in place; a missing name is added at the end.
    Nothing else in the file changes. The file is only ever written with mode 0600.
    A link, or a file that is not this user's, is refused with ValueError."""
    try:
        # Tighten an existing file before any secret goes into it.
        text = read_own_file(path, tighten=True)
    except ValueError as why:
        raise ValueError(f"{path}: {why}") from None
    lines = text.splitlines() if text is not None else []
    done: dict[str, str] = {}
    for name, value in values.items():
        pattern = re.compile(rf"^(\s*(?:export\s+)?){re.escape(name)}\s*=(.*)\Z")
        for i, line in enumerate(lines):
            found = pattern.match(line)
            if not found:
                continue
            if has_value(found.group(2)):
                done[name] = "kept"
            else:
                lines[i] = f"{found.group(1)}{name}={value}"
                done[name] = "written"
            break
        else:
            lines.append(f"{name}={value}")
            done[name] = "written"
    # Written beside the target and moved over it in one step, so a crash part-way leaves
    # the old file whole instead of an empty one. mkstemp creates the file 0600, so the
    # secrets never sit in a file with looser permissions. os.replace swaps the name
    # itself, so a link made after the check above is replaced, never followed.
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as out:
            out.write("\n".join(lines) + "\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    return done
