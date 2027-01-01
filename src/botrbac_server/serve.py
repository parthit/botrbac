"""`botrbac serve`: run the website and the MCP server on this computer.

The second way in besides api/index.py (Vercel): an install of `botrbac[server]` has no
checkout to run `uvicorn api.index:app` from. botrbac_cli owns the command line and loads this
module by name only when `serve` runs, so a CLI-only install never imports the server.

Three jobs, one per function: `init` writes a starter env file with fresh secrets, `check`
says which settings are still missing, `run` starts uvicorn. Secret values are never printed.
"""

import errno
import io
import ipaddress
import os
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

from dotenv import dotenv_values
from pydantic import SecretStr, ValidationError

from .config import Settings, setting_name
from .envfile import (
    check_env_target,
    is_set,
    new_cron,
    new_secrets,
    new_vapid,
    read_own_file,
    write_env,
)
from .errors import report_exception
from .setup_check import setup_steps

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
DEFAULT_ENV_FILE = ".env"
# Seconds between two looks at what has fallen due.
TICK_EVERY = 60.0
DOCS = "https://github.com/parthit/botrbac/blob/main/docs/self-hosting.md"
SETTINGS_DOCS = "https://github.com/parthit/botrbac/blob/main/docs/settings.md"


def command() -> str:
    """How to type this command again here: `uv run botrbac` when this run came through
    `uv run` (a checkout, where `botrbac` is not on PATH), plain `botrbac` otherwise."""
    return "uv run botrbac" if os.environ.get("UV_RUN_RECURSION_DEPTH") else "botrbac"


def _plain(message: str) -> str:
    """A validation message without pydantic's "Value error, " in front of it."""
    return message.removeprefix("Value error, ")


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


# Names a settings file never sets. They are not Bot RBAC settings: they choose the proxy
# and the certificates every outgoing request trusts (the Google, Notion and Microsoft token
# exchanges included), how Python and the dynamic loader start, which addresses uvicorn takes
# client IPs from, or make this look like Vercel. Set one in the environment if you mean it.
_REFUSED_NAMES = frozenset({"REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "FORWARDED_ALLOW_IPS", "PATH"})
_REFUSED_PREFIXES = ("SSL_", "PYTHON", "LD_", "DYLD_", "VERCEL")


def refused_name(name: str) -> bool:
    """Whether a settings file is never allowed to set `name`."""
    upper = name.upper()
    return (
        upper.endswith("_PROXY") or upper in _REFUSED_NAMES or upper.startswith(_REFUSED_PREFIXES)
    )


def load_env(path: Path, *, text: str | None = None) -> list[str]:
    """Put the env file's values into this process, as `uv run --env-file` does, and return
    the names it set. A variable that is already set in the environment wins. Names that
    are not Bot RBAC settings and steer the network, TLS or Python (`refused_name`) are
    skipped and named on stderr. `text` is the file's content when the caller already
    read it (the automatic `.env`, read through a handle that was checked)."""
    values = dotenv_values(stream=io.StringIO(text)) if text is not None else dotenv_values(path)
    loaded = []
    skipped = []
    for name, value in values.items():
        if refused_name(name):
            skipped.append(name)
            continue
        if not value or name in os.environ:
            continue
        os.environ[name] = value
        loaded.append(name)
    if skipped:
        print(
            f"Not set from {path}: {', '.join(skipped)}. These steer the network, TLS or "
            "Python, not Bot RBAC; set them in the environment if you mean to.",
            file=sys.stderr,
            flush=True,
        )
    return loaded


def read_found_env(path: Path) -> str:
    """The text of a `.env` nobody named, or ValueError saying why it is not read.

    It is read only when it is a regular file (not a link), and, where the system has
    owners, owned by whoever runs this and not writable by anyone else: a folder someone
    else made (a cloned repository, a shared folder) must not decide who the admin is or
    where the store is. `--init` writes a file that passes."""
    text = read_own_file(path, private=True)
    if text is None:
        raise ValueError("it is gone")
    return text


def init(path: Path, host: str, port: int, *, push: bool = False, cron: bool = False) -> int:
    """Write the starter file (when there is none) and fill in secrets that have no value."""
    try:
        # A link or someone else's file is refused before anything is written.
        check_env_target(path)
    except ValueError as why:
        print(
            f"Not writing secrets: {why}. Name a file of your own with --env-file "
            "(for a link, the file it points at).",
            file=sys.stderr,
        )
        return 1
    created = not os.path.lexists(path)
    if created:
        text = STARTER.format(docs=SETTINGS_DOCS, base=base_url(host, port))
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
    print(f"  2. {command()} serve{options(path, host, port)} --check")
    print(f"  3. {command()} serve{options(path, host, port)}")
    return 0


def options(path: Path | None, host: str, port: int) -> str:
    """The options that repeat this run: a settings file other than ./.env (found without
    naming it), and a host or port other than the defaults. "" or " --opt value ..."."""
    parts = []
    if path is not None and path != Path(DEFAULT_ENV_FILE):
        parts.append(f"--env-file {path}")
    if host != DEFAULT_HOST:
        parts.append(f"--host {host}")
    if port != DEFAULT_PORT:
        parts.append(f"--port {port}")
    return "".join(f" {part}" for part in parts)


def _settings() -> Settings | list[str]:
    """The settings, or one line per value that cannot be used (names, never values)."""
    try:
        return Settings()
    except ValidationError as exc:
        lines = []
        for err in exc.errors(include_input=False, include_url=False):
            name = setting_name(".".join(str(p) for p in err["loc"])) or "settings"
            text = _plain(err["msg"])
            # A message that already starts with the setting's name is not prefixed again.
            lines.append(text if text.startswith(f"{name} ") else f"{name}: {text}")
        return lines


def check(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, env_path: Path | None = None) -> int:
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
    for step in setup_steps(settings, on_vercel=False):
        if not step.optional and not step.done:
            print(f"  {step.title} ({', '.join(step.names)}): {step.todo}")
    picker = [name for name in later if name.startswith("GOOGLE_")]
    for name in picker:
        print(f"! {name} is not set: people cannot add files until it is")
    wrong, doubtful = _google_client_mixups(settings)
    for line in wrong:
        print(f"✗ {line}")
    for line in doubtful:
        print(f"! {line}")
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
    host_named = urlparse(settings.app_base_url or "").hostname or ""
    public = bool(settings.app_base_url) and not _is_loopback(host_named)
    if public and not settings.allowed_emails:
        print(
            "! ALLOWED_EMAILS is not set: any Google account your Google app lets through can "
            "sign in and connect its own Drive. Set it to the addresses that may use this server"
        )
    if needed or wrong:
        print(f"Not ready: fix the names marked ✗. {DOCS}#run-it-on-your-computer")
        return 1
    print(f"✓ ready: {command()} serve{options(env_path, host, port)}")
    return 0


_GOOGLE_ID_END = ".apps.googleusercontent.com"


def _google_client_mixups(settings: Settings) -> tuple[list[str], list[str]]:
    """Google values pasted into the wrong setting: (certainly wrong, worth a look).

    A secret shaped like a client ID cannot work, so it fails the check. The rest are
    warnings: Google's own sign-in is what decides, with a vaguer message.
    """

    def value(secret: SecretStr | str | None) -> str:
        if isinstance(secret, SecretStr):
            secret = secret.get_secret_value()
        return (secret or "").strip()

    client_id = value(settings.google_oauth_client_id)
    secret = value(settings.google_oauth_client_secret)
    picker = value(settings.google_picker_api_key)
    wrong: list[str] = []
    doubtful: list[str] = []
    if secret.endswith(_GOOGLE_ID_END):
        wrong.append(
            "GOOGLE_OAUTH_CLIENT_SECRET is a client ID (it ends in "
            f"{_GOOGLE_ID_END}): are the ID and the secret swapped?"
        )
    elif client_id and not client_id.endswith(_GOOGLE_ID_END):
        doubtful.append(
            f"GOOGLE_OAUTH_CLIENT_ID usually ends in {_GOOGLE_ID_END}; copy the Client ID from "
            "Google Cloud → APIs & Services → Credentials"
        )
    if picker and not picker.startswith("AIza"):
        doubtful.append(
            "GOOGLE_PICKER_API_KEY usually starts with AIza; copy the API key from Google Cloud "
            "→ APIs & Services → Credentials → API keys (not the client secret)"
        )
    return wrong, doubtful


def _port_taken(host: str, port: int) -> str | None:
    """Why `host:port` cannot be listened on, in words, or None when it can."""
    import socket

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return None  # uvicorn reports a name it cannot resolve itself
    family, kind, proto, _, address = infos[0]
    with socket.socket(family, kind, proto) as probe:
        # As uvicorn binds: on Linux and macOS SO_REUSEADDR only lets a socket left in
        # TIME_WAIT be reused. On Windows it lets bind share a port another program is
        # listening on, so the probe would always pass: leave it off there.
        if sys.platform != "win32":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(address)
        except OSError as exc:
            if exc.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", -1)):
                return f"port {port} is already in use on {host}"
            return None
    return None


def run(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, env_path: Path | None = None) -> int:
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
    taken = _port_taken(host, port)
    if taken:
        print(
            f"botrbac serve cannot start: {taken}. Stop the other program using port {port}, "
            f"or pick another port with --port (and set APP_BASE_URL to match).",
            file=sys.stderr,
        )
        return 1
    print(f"Bot RBAC is starting at {here} (Ctrl+C stops it).", flush=True)
    if settings.app_base_url and settings.app_base_url != here and _is_loopback(host):
        print(
            f"Note: APP_BASE_URL is {settings.app_base_url}, but this server listens at {here}. "
            "Sign-in returns to APP_BASE_URL, so open the site there or change one of them.",
            flush=True,
        )
    if missing:
        then = (
            f"Fill them in {env_path}, then check with: {command()} serve --check"
            if env_path is not None
            else f"Make a settings file with: {command()} serve --init"
        )
        print(
            f"Setup is incomplete ({', '.join(missing)}): the site shows what to set. {then}",
            flush=True,
        )
    if not _is_loopback(host):
        print(
            f"Listening on {host}: other computers can reach this server. It speaks plain "
            "http, so put an https proxy in front of it before anyone signs in from elsewhere.",
            flush=True,
        )
    # No uvicorn access log: it writes each request's full path and query string (sign-in
    # codes, attachment download links) and the caller's address. The app logs its own
    # request line with the route template instead (observability.py).
    app = build_app()
    if app.state.events is not None:
        start_ticking(app.state.events.runner.tick)
    uvicorn.run(app, host=host, port=port, log_level="info", access_log=False)
    return 0


def start_ticking(tick: Callable[[], int], every: float = TICK_EVERY) -> threading.Event:
    """Do what has fallen due once a minute while this server runs, so nobody has to set up a
    scheduler for it. Setting the event it returns stops it."""
    stop = threading.Event()

    def loop() -> None:
        while not stop.wait(every):
            try:
                tick()
            except Exception as exc:  # noqa: BLE001 - reported; the next minute tries again
                report_exception(exc, where="tick")

    # A daemon: it never keeps a server that was told to stop.
    threading.Thread(target=loop, name="tick", daemon=True).start()
    return stop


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
    if env_file:
        if not path.is_file():
            print(
                f"{path} does not exist. Make it with: {command()} serve --init --env-file {path}"
            )
            return 1
        names = load_env(path)
        print(f"Settings: {len(names)} read from {path}.", flush=True)
    elif os.path.lexists(path):
        # Nobody named this file: it is whatever `.env` the current folder holds, and it
        # can set OWNER_EMAIL (who the admin is) and DATABASE_URL (where the store is).
        try:
            text = read_found_env(path)
        except ValueError as why:
            print(
                f"Not reading {path.absolute()}: {why}. If it is your settings file, make it "
                f"yours and private (chmod 600 {path}), or name it with "
                f"--env-file {path.resolve()}.",
                file=sys.stderr,
            )
            return 1
        names = load_env(path, text=text)
        print(f"Settings: {len(names)} read from {path}.", flush=True)
        # Say exactly which file that was.
        print(
            f"  That is {path.resolve()}, found in this folder. To use another file, "
            "or none from here, give --env-file.",
            flush=True,
        )
    read = path if env_file or os.path.lexists(path) else None
    return check(host, port, read) if do_check else run(host, port, read)
