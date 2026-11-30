"""Generate SESSION_SECRET and ENCRYPTION_KEY for the dashboard.

Usage:
    uv run python scripts/make_secrets.py                    # print both lines
    uv run python scripts/make_secrets.py --write-env .env   # write them, print names only

Paste both lines into Vercel -> Settings -> Environment Variables. Keep them secret.
Changing SESSION_SECRET signs everyone out. Changing ENCRYPTION_KEY makes the stored
refresh tokens unreadable, so you would have to sign in and connect the bot again.

`--write-env FILE` is for a coding agent (or a script): the values go into FILE and are
never shown. A variable that already has a value there is kept, so running it twice
changes nothing.
"""

import argparse
import re
import secrets
from pathlib import Path

from cryptography.fernet import Fernet


def new_secrets() -> dict[str, str]:
    return {
        "SESSION_SECRET": secrets.token_urlsafe(48),
        "ENCRYPTION_KEY": Fernet.generate_key().decode(),
    }


def write_env(path: Path, values: dict[str, str]) -> dict[str, str]:
    """Set each name in the env file at `path` unless it already has a value there.
    Returns {name: "written" | "kept"}. An empty `NAME=` line is filled in place; a
    missing name is added at the end. Nothing else in the file changes."""
    lines = path.read_text().splitlines() if path.exists() else []
    done: dict[str, str] = {}
    for name, value in values.items():
        pattern = re.compile(rf"^\s*{re.escape(name)}\s*=(.*)$")
        for i, line in enumerate(lines):
            found = pattern.match(line)
            if not found:
                continue
            if found.group(1).strip().strip("'\""):
                done[name] = "kept"
            else:
                lines[i] = f"{name}={value}"
                done[name] = "written"
            break
        else:
            lines.append(f"{name}={value}")
            done[name] = "written"
    path.write_text("\n".join(lines) + "\n")
    path.chmod(0o600)
    return done


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--write-env",
        metavar="FILE",
        help="write the values into this env file (existing values are kept) and print "
        "only the names, not the secrets",
    )
    args = parser.parse_args(argv)
    values = new_secrets()
    if args.write_env:
        for name, what in write_env(Path(args.write_env), values).items():
            print(f"{name}: {what}" + (" (already set)" if what == "kept" else ""))
        return
    for name, value in values.items():
        print(f"{name}={value}")


if __name__ == "__main__":
    main()
