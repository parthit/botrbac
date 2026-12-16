"""`botrbac serve`: run the website and the MCP server on this computer.

The second way in besides api/index.py (Vercel): an install of `botrbac[server]` has no
checkout to run `uvicorn api.index:app` from. botrbac_cli owns the command line and loads this
module by name only when `serve` runs, so a CLI-only install never imports the server.

Three jobs, one per function: `init` writes a starter env file with fresh secrets, `check`
says which settings are still missing, `run` starts uvicorn. Secret values are never printed.
"""

import ipaddress
import os
import sys
from pathlib import Path

from dotenv import dotenv_values
from pydantic import ValidationError

from .config import Settings, setting_name
from .envfile import is_set, new_cron, new_secrets, new_vapid, write_env

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
DEFAULT_ENV_FILE = ".env"
DOCS = "https://github.com/parthit/botrbac/blob/main/docs/self-hosting.md"

# What `--init` writes into a new file: the names a local server needs, in the order
# docs/self-hosting.md fills them. The secrets are added below these by write_env.
# tests/test_serve.py checks every name here is one Settings reads.
STARTER = """\
# Bot RBAC settings for `botrbac serve`. Keep this file private: it holds secrets.
# Every setting and what it does: {docs}

# Google Cloud -> Credentials -> OAuth client ID of type "Web application".
# Authorized redirect URI: {base}/auth/callback
GOOGLE_OAUTH_CLIENT_ID=
GOOGLE_OAUTH_CLIENT_SECRET=

# Your Google address. The admin, and the only account that can open /admin.
OWNER_EMAIL=

# The address people open this server at, no trailing slash.
APP_BASE_URL={base}

# Google's file picker: how files are added. An API key restricted to the Picker API,
# and the Cloud project's number (digits).
GOOGLE_PICKER_API_KEY=
GOOGLE_CLOUD_PROJECT_NUMBER=

# Storage. Leave all of these empty to keep data in memory (lost when the server stops).
# UPSTASH_REDIS_REST_URL=
# UPSTASH_REDIS_REST_TOKEN=
# DATABASE_URL=postgresql://...
"""


def base_url(host: str, port: int) -> str:
    """The address a browser on this computer opens for `host` and `port`."""
    name = "localhost" if _is_loopback(host) or host in ("0.0.0.0", "::") else host  # noqa: S104
    if ":" in name:
        name = f"[{name}]"
    return f"http://{name}:{port}"


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def load_env(path: Path) -> list[str]:
    """Put the env file's values into this process, as `uv run --env-file` does, and return
    the names it set. A variable that is already set in the environment wins."""
    loaded = []
    for name, value in dotenv_values(path).items():
        if not value or name in os.environ:
            continue
        os.environ[name] = value
        loaded.append(name)
    return loaded


def init(path: Path, host: str, port: int, *, push: bool = False, cron: bool = False) -> int:
    """Write the starter file (when there is none) and fill in secrets that have no value."""
    created = not path.exists()
    if created:
        text = STARTER.format(docs=DOCS, base=base_url(host, port))
        # 0600 from the first byte: the secrets go into this file next.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as out:
            out.write(text)
    values = new_secrets()
    if cron:
        values.update(new_cron())
    kept: dict[str, str] = {}
    if push:
        pair = new_vapid()
        # The two halves of a key pair only work together: keep both or write both.
        if any(is_set(path, name) for name in pair):
            kept = dict.fromkeys(pair, "kept")
        else:
            values.update(pair)
    done = {**write_env(path, values), **kept}
    print(f"{'Created' if created else 'Updated'} {path} (readable only by you).")
    for name, what in done.items():
        print(f"  {name}: {what}" + (" (already set)" if what == "kept" else ""))
    print("Next:")
    print(f"  1. Fill in the Google settings in {path}: {DOCS}#run-it-on-your-computer")
    print(f"  2. botrbac serve --env-file {path} --check")
    print(f"  3. botrbac serve --env-file {path}")
    return 0


def _settings() -> Settings | list[str]:
    """The settings, or one line per value that cannot be used (names, never values)."""
    try:
        return Settings()
    except ValidationError as exc:
        return [
            f"{setting_name('.'.join(str(p) for p in err['loc'])) or 'settings'}: {err['msg']}"
            for err in exc.errors(include_input=False, include_url=False)
        ]


def check(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> int:
    """Say what is set and what is missing. 0 when the dashboard can run."""
    settings = _settings()
    if isinstance(settings, list):
        print("These settings have a value the server cannot use:")
        for line in settings:
            print(f"  ✗ {line}")
        return 1
    needed = settings.dashboard_missing()
    later = [name for name in settings.missing_settings() if name not in needed]
    for name in needed:
        print(f"✗ {name} is not set")
    picker = [name for name in later if name.startswith("GOOGLE_")]
    for name in picker:
        print(f"! {name} is not set: people cannot add files until it is")
    if settings.postgres_configured:
        print("✓ storage: Postgres")
    elif settings.redis_configured:
        print("✓ storage: Redis")
    else:
        print("! storage: in memory, so everything is lost when the server stops")
    here = base_url(host, port)
    if settings.app_base_url and settings.app_base_url != here and _is_loopback(host):
        print(
            f"! APP_BASE_URL is {settings.app_base_url}, and this server would listen at "
            f"{here}: sign-in returns to APP_BASE_URL"
        )
    if needed:
        print(f"Not ready: set the names marked ✗. {DOCS}#run-it-on-your-computer")
        return 1
    print("✓ ready: botrbac serve")
    return 0


def run(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> int:
    """Start the server and block until it stops."""
    settings = _settings()
    if isinstance(settings, list):
        print(
            "botrbac serve cannot start. These settings have a value it cannot use:",
            file=sys.stderr,
        )
        for line in settings:
            print(f"  ✗ {line}", file=sys.stderr)
        return 1
    import uvicorn

    from .server import build_app

    missing = settings.dashboard_missing()
    here = base_url(host, port)
    print(f"Bot RBAC is starting at {here} (Ctrl+C stops it).", flush=True)
    if missing:
        print(
            f"Setup is incomplete ({', '.join(missing)}): the site shows what to set. "
            "Run: botrbac serve --init",
            flush=True,
        )
    if not _is_loopback(host):
        print(
            f"Listening on {host}: other computers can reach this server. It speaks plain "
            "http, so put an https proxy in front of it before anyone signs in from elsewhere.",
            flush=True,
        )
    uvicorn.run(build_app(), host=host, port=port, log_level="info")
    return 0


def main(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    env_file: str | None = None,
    do_init: bool = False,
    do_check: bool = False,
    push: bool = False,
    cron: bool = False,
) -> int:
    """What `botrbac serve` calls with its parsed options."""
    path = Path(env_file or DEFAULT_ENV_FILE)
    if do_init:
        return init(path, host, port, push=push, cron=cron)
    if env_file and not path.is_file():
        print(f"{path} does not exist. Make it with: botrbac serve --init --env-file {path}")
        return 1
    if path.is_file():
        names = load_env(path)
        print(f"Settings: {len(names)} read from {path}.", flush=True)
        if not env_file:
            # Nobody named this file: it is whatever `.env` the current folder holds, and it
            # can set OWNER_EMAIL (who the admin is). Say exactly which file that was.
            print(
                f"  That is {path.resolve()}, found in this folder. To use another file, "
                "or none from here, give --env-file.",
                flush=True,
            )
    return check(host, port) if do_check else run(host, port)
