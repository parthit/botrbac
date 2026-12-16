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
from pathlib import Path

from scoped_drive_mcp.envfile import (
    VAPID_NAMES,
    is_set,
    new_cron,
    new_secrets,
    new_vapid,
    write_env,
)

__all__ = ["VAPID_NAMES", "main", "new_cron", "new_secrets", "new_vapid", "write_env"]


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
        if args.push and any(is_set(path, name) for name in VAPID_NAMES):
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
