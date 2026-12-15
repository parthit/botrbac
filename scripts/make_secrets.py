"""Generate SESSION_SECRET and ENCRYPTION_KEY for the dashboard.

Usage:
    uv run python scripts/make_secrets.py                    # print both lines
    uv run python scripts/make_secrets.py --write-env .env   # write them, print names only

Paste both lines into Vercel -> Settings -> Environment Variables. Keep them secret.
Changing SESSION_SECRET signs everyone out. Changing ENCRYPTION_KEY makes the stored
refresh tokens unreadable, so everyone would have to connect Google Drive (and Notion or
OneDrive) again in Settings.

`--push` also makes a VAPID key pair for browser push notifications (VAPID_PUBLIC_KEY and
VAPID_PRIVATE_KEY; set VAPID_SUBJECT to mailto:you@example.com yourself). Changing the pair
turns notifications off in every browser until each person turns them on again.

`--cron` also makes CRON_SECRET, which Vercel sends with the daily clean-up cron in
vercel.json (/internal/sweep). Without it that route does not exist and the cron gets a 404.

`--write-env FILE` is for a coding agent (or a script): the values go into FILE and are
never shown. A variable that already has a value there is kept, so running it twice
changes nothing.
"""

import argparse
import contextlib
import os
import re
import secrets
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet

from scoped_drive_mcp.webpush import make_vapid_keys

VAPID_NAMES = ("VAPID_PUBLIC_KEY", "VAPID_PRIVATE_KEY")


def new_secrets() -> dict[str, str]:
    return {
        "SESSION_SECRET": secrets.token_urlsafe(48),
        "ENCRYPTION_KEY": Fernet.generate_key().decode(),
    }


def new_cron() -> dict[str, str]:
    return {"CRON_SECRET": secrets.token_hex(32)}


def new_vapid() -> dict[str, str]:
    public, private = make_vapid_keys()
    return dict(zip(VAPID_NAMES, (public, private), strict=True))


def _set_in(path: Path, name: str) -> bool:
    if not path.exists():
        return False
    pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(name)}\s*=(.*)$")
    return any(
        (found := pattern.match(line)) and _has_value(found.group(1))
        for line in path.read_text().splitlines()
    )


def _has_value(raw: str) -> bool:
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
    lines = path.read_text().splitlines() if path.exists() else []
    done: dict[str, str] = {}
    for name, value in values.items():
        pattern = re.compile(rf"^(\s*(?:export\s+)?){re.escape(name)}\s*=(.*)$")
        for i, line in enumerate(lines):
            found = pattern.match(line)
            if not found:
                continue
            if _has_value(found.group(2)):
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


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--write-env",
        metavar="FILE",
        help="write the values into this env file (existing values are kept) and print "
        "only the names, not the secrets",
    )
    parser.add_argument(
        "--push", action="store_true", help="also make a VAPID key pair for push notifications"
    )
    parser.add_argument(
        "--cron", action="store_true", help="also make CRON_SECRET for the daily clean-up cron"
    )
    args = parser.parse_args(argv)
    values = new_secrets()
    if args.cron:
        values.update(new_cron())
    if args.push:
        values.update(new_vapid())
    if args.write_env:
        path = Path(args.write_env)
        kept: dict[str, str] = {}
        # The two halves of a key pair only work together: keep both or write both.
        if args.push and any(_set_in(path, name) for name in VAPID_NAMES):
            for name in VAPID_NAMES:
                del values[name]
                kept[name] = "kept"
        for name, what in {**write_env(path, values), **kept}.items():
            print(f"{name}: {what}" + (" (already set)" if what == "kept" else ""))
        return
    for name, value in values.items():
        print(f"{name}={value}")


if __name__ == "__main__":
    main()
