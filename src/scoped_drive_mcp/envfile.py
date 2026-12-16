"""Secrets for a self-hosted copy and the env file they are kept in.

What `scripts/make_secrets.py` and `botrbac serve --init` share: making SESSION_SECRET,
ENCRYPTION_KEY, CRON_SECRET and a VAPID pair, and writing them into an env file without ever
showing them or replacing a value that is already there.
"""

import contextlib
import os
import re
import secrets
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
    pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(name)}\s*=(.*)$")
    return any(
        (found := pattern.match(line)) and has_value(found.group(1))
        for line in path.read_text().splitlines()
    )


def has_value(raw: str) -> bool:
    """Whether the text after `NAME=` sets something: not empty, not only quotes, and
    not only an inline comment (`NAME= # fill me`)."""
    value = raw.strip()
    if value.startswith("#"):
        return False
    return bool(value.strip("'\""))


def write_env(path: Path, values: dict[str, str]) -> dict[str, str]:
    """Set each name in the env file at `path` unless it already has a value there.
    Returns {name: "written" | "kept"}. A line `NAME=` or `export NAME=` that is empty
    (or holds only a comment) is filled in place; a missing name is added at the end.
    Nothing else in the file changes. The file is only ever written with mode 0600."""
    # A link is followed: the file it points at is the one written and tightened, and the
    # link stays a link (os.replace on the link itself would swap it for a plain file).
    path = path.resolve()
    lines = path.read_text().splitlines() if path.exists() else []
    done: dict[str, str] = {}
    for name, value in values.items():
        pattern = re.compile(rf"^(\s*(?:export\s+)?){re.escape(name)}\s*=(.*)$")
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
    if path.exists():
        # Tighten an existing file before any secret goes into it.
        path.chmod(0o600)
    # Written beside the target and moved over it in one step, so a crash part-way leaves
    # the old file whole instead of an empty one. mkstemp creates the file 0600, so the
    # secrets never sit in a file with looser permissions.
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
