"""Settings loaded from environment variables only (no credential files on disk).

Only malformed values make the settings fail to load. Settings the
dashboard or the bot connection need are optional at load time; `missing_settings()` reports
which ones are absent so the signed-in admin overview can list them (names only, never values).
The public /health route stays a liveness check and does not repeat that list.
"""

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Literal
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

if TYPE_CHECKING:
    from .store.wrappers import KeyRing

_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
_TOKEN_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_DRIVE_ID = re.compile(r"^[A-Za-z0-9_-]{10,200}$")
# Each address keys its own store (`u:{email}:`), so ':' and control, whitespace and
# Redis glob characters are refused (see store.tenant_prefix).
_EMAIL_CHAR = r"[^@:\s\x00-\x1f\x7f*?\[\]\\]"
_EMAIL = re.compile(rf"^{_EMAIL_CHAR}+@{_EMAIL_CHAR}+\.{_EMAIL_CHAR}+$")
_HOST_NAME = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
_PROJECT_NUMBER = re.compile(r"^[0-9]{6,20}$")
_LOCAL_HOSTS = ("localhost", "127.0.0.1")
# Settings that have more than one variable name. Vercel's Upstash integration sets the
# KV_REST_API_* names, an Upstash account the UPSTASH_REDIS_REST_* ones: messages name both,
# so nobody is told about a variable they never set.
REDIS_URL_NAMES = "KV_REST_API_URL / UPSTASH_REDIS_REST_URL"
REDIS_TOKEN_NAMES = "KV_REST_API_TOKEN / UPSTASH_REDIS_REST_TOKEN"  # noqa: S105 - names only
_REDIS_PREFIXES = ("KV_REST_API_", "UPSTASH_")
SETTING_NAMES = {
    "redis_rest_url": REDIS_URL_NAMES,
    "redis_rest_token": REDIS_TOKEN_NAMES,
    "database_url": "DATABASE_URL / POSTGRES_URL",
}


def setting_name(field: str) -> str:
    """The variable name(s) a person sets for a settings field, for messages and logs."""
    return SETTING_NAMES.get(field.lower(), field.upper())


# Where this deployment's code lives. It is shown as a link on every page and baked into
# the Terminal install script as `git+<url>`, so only a plain https address of a
# repository passes: no user or password (no `@`), no query or fragment, no spaces,
# quotes or other characters a shell or HTML would read. Used with fullmatch.
DEFAULT_SOURCE_REPO = "https://github.com/parthit/botrbac"
_SOURCE_REPO = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~-]+)+")
# A git tag, branch or commit the installer may be pinned to. The same care: it follows
# `@` in that `git+<url>`. No `..`, `@`, `~`, `^`, `:` or spaces, which git gives meaning.
_INSTALL_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
_COMMIT_SHA = re.compile(r"[0-9a-f]{40}")
_GIT_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")


def clean_source_repo(value: str) -> str | None:
    """`value` as a repository address safe to bake into a script and a page, or None."""
    value = value.strip().rstrip("/")
    if len(value) > 200 or not _SOURCE_REPO.fullmatch(value):
        return None
    host = value.removeprefix("https://").split("/", 1)[0]
    # A dot-only path segment (`/../`) is a different place than it reads as.
    if any(part.strip(".") == "" for part in value.split("/")[3:]) or host.strip(".-") == "":
        return None
    return value


def clean_install_ref(value: str) -> str | None:
    """`value` as a git ref safe to follow `@` in a `git+https://…` address, or None."""
    value = value.strip()
    if not _INSTALL_REF.fullmatch(value) or ".." in value or value.endswith(("/", ".")):
        return None
    # Names git itself refuses (git check-ref-format): an empty path component, or one
    # that starts with a dot or ends in ".lock". Refused here so it shows at startup,
    # not as a failed install on someone's computer.
    if any(not part or part.startswith(".") or part.endswith(".lock") for part in value.split("/")):
        return None
    return value


class Role(StrEnum):
    VIEWER = "viewer"
    EDITOR = "editor"
    ADMIN = "admin"


@dataclass(frozen=True)
class TokenEntry:
    name: str
    role: Role
    sha256: str


def parse_api_tokens(raw: str) -> list[TokenEntry]:
    """Parse `name:role:sha256hex,name:role:sha256hex,...`."""
    entries: list[TokenEntry] = []
    seen_names: set[str] = set()
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = chunk.split(":")
        if len(parts) != 3:
            raise ValueError("each API_TOKENS entry must look like name:role:sha256hex")
        name, role, digest = (p.strip() for p in parts)
        digest = digest.lower()
        if not _TOKEN_NAME.fullmatch(name):
            raise ValueError(f"invalid token name {name!r} (use letters, digits, _ . -)")
        if name in seen_names:
            raise ValueError(f"duplicate token name {name!r}")
        try:
            parsed_role = Role(role.lower())
        except ValueError:
            raise ValueError(
                f"invalid role {role!r} for token {name!r} (use viewer, editor or admin)"
            ) from None
        if not _SHA256_HEX.fullmatch(digest):
            raise ValueError(f"token {name!r} hash must be 64 lowercase hex characters (SHA-256)")
        seen_names.add(name)
        entries.append(TokenEntry(name=name, role=parsed_role, sha256=digest))
    if not entries:
        raise ValueError("API_TOKENS must contain at least one entry")
    return entries


def _secret_set(value: SecretStr | None) -> bool:
    return value is not None and bool(value.get_secret_value().strip())


def _real_secret(value: SecretStr | None) -> bool:
    """Set, and not a placeholder such as REPLACE_WITH_..."""
    if not _secret_set(value):
        return False
    assert value is not None
    return not value.get_secret_value().strip().upper().startswith("REPLACE")


class Settings(BaseSettings):
    # A value that is refused is never repeated in the error: it may be a secret.
    model_config = SettingsConfigDict(
        env_file=None, extra="ignore", case_sensitive=False, hide_input_in_errors=True
    )

    # Optional since phase 2: when set it is one more allowlisted root folder.
    root_folder_id: str | None = None
    auth_mode: Literal["oauth_bot"] = "oauth_bot"

    google_oauth_client_id: SecretStr | None = None
    google_oauth_client_secret: SecretStr | None = None
    # Optional since phase 2: the bot can be connected from the dashboard instead.
    google_oauth_refresh_token: SecretStr | None = None

    # Optional legacy bearer tokens for the admin (xAI API, scripts). Assistants that
    # connect with OAuth do not need them.
    api_tokens: Annotated[list[TokenEntry], NoDecode] = Field(default_factory=list)

    owner_email: str | None = None
    # Optional. When set, only these addresses (plus OWNER_EMAIL) can sign in.
    allowed_emails: Annotated[frozenset[str], NoDecode] = frozenset()
    app_base_url: str | None = None
    # Optional. Shown on the home page and in the footer as who to write to about this
    # site. Leave unset to show nothing.
    contact_email: str | None = None
    session_secret: SecretStr | None = None
    encryption_key: SecretStr | None = None
    # While ENCRYPTION_KEY is being replaced: the key (or keys, comma-separated, newest
    # first) it replaced. They open and check what is stored; nothing new is written with
    # them. Remove it once /admin says nothing needs it (docs/incident-response.md).
    encryption_key_previous: SecretStr | None = None
    # Local testing only: also accept this server's own /oauth/done as an OAuth redirect.
    oauth_test_callback: bool = False
    # Also accept http://localhost:8787/callback and http://127.0.0.1:8787/callback as
    # OAuth redirects. No supported assistant uses them, and any program on the approver's
    # computer could be listening there, so they are off unless you run such a client.
    oauth_loopback_callback: bool = False
    # You set it in Vercel (Project → Settings → Environment Variables); its cron sends it as
    # `Authorization: Bearer …`. The daily clean-up route exists only when this is set.
    cron_secret: SecretStr | None = None
    # A scraper sends it as `Authorization: Bearer …` to /internal/metrics (Prometheus text).
    # That route exists only when this is set to 32 or more characters (metrics.py).
    metrics_token: SecretStr | None = None
    # The few operational counters kept in the store (metrics.py): one extra write per tool
    # call. 0 turns them off; the metric log lines are written either way.
    metrics_counters: bool = True
    # Wake-up pings to paired assistants are on whenever WEBHOOK_KEK is set.
    webhook_kek: SecretStr | None = None
    webhook_host_allowlist: str = "api2.cursor.sh,api.anthropic.com"
    # Agent identity (Workload Authorization Grants, wag.py): hosts whose issuers an owner
    # may trust on Connections. Empty turns it off.
    wag_issuer_hosts: str = "identity.anthropic.com"
    # Optional: email a person when an assistant files an access request (notify.py). On
    # when SMTP_HOST and NOTIFY_FROM are both set. Port 465 uses TLS from the first byte;
    # any other port must offer STARTTLS.
    smtp_host: str | None = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    notify_from: str | None = None
    # Optional: browser push notifications (webpush.py) when something waits for a person.
    # On when all three are set. Make a pair with `uv run python scripts/make_secrets.py`.
    # VAPID_SUBJECT is a mailto: address or an https URL push services can reach you at.
    vapid_public_key: str | None = None
    vapid_private_key: SecretStr | None = None
    vapid_subject: str | None = None
    # Optional: Notion as a second connection (a public OAuth "developer connection").
    # Notion is offered on Settings only when both are set.
    notion_oauth_client_id: SecretStr | None = None
    notion_oauth_client_secret: SecretStr | None = None
    # Off: Notion is read-only, as it always was. On: connections that may edit get
    # notion_create_page (a new page under an allowed page, or a row in an allowed
    # database). It also needs the "Insert content" capability on the connection in
    # Notion. See docs/notion.md.
    notion_allow_create: bool = False
    # Optional: Microsoft OneDrive (an app registered in Microsoft Entra). Offered on
    # Settings only when both are set. Reads, plus writes for connections that may edit
    # (Files.ReadWrite); see docs/onedrive.md.
    onedrive_oauth_client_id: SecretStr | None = None
    onedrive_oauth_client_secret: SecretStr | None = None
    # Optional: X (Twitter), an OAuth 2.0 app in the X developer portal ("Web App",
    # a confidential client). Offered on Settings only when both are set.
    twitter_oauth_client_id: SecretStr | None = None
    twitter_oauth_client_secret: SecretStr | None = None
    # Off: X is read-only. On: connections that may edit get twitter_create_post, and
    # Connect X also asks X for permission to post. See docs/twitter.md.
    twitter_allow_post: bool = False
    # Off: nothing likes or reposts. On: connections that may edit get twitter_like and
    # twitter_repost, and Connect X also asks X for permission to like and post. Each
    # person still chooses, on Files → X, which of these their assistants may do.
    twitter_allow_engage: bool = False
    # Optional: Gmail, read-only, under the labels each person allows. A Google OAuth
    # client of its own, in a Google Cloud project apart from the Drive one (Gmail's
    # scopes are restricted; see docs/gmail.md). Offered only when both are set.
    gmail_oauth_client_id: SecretStr | None = None
    gmail_oauth_client_secret: SecretStr | None = None
    # Optional: Link by Stripe, for one-time cards the person approves one by one. The
    # three values of an application registered (and approved by Stripe) under Link
    # settings in the Stripe Dashboard. Offered only when all are set, with an
    # ENCRYPTION_KEY. See docs/link.md.
    link_oauth_client_id: SecretStr | None = None
    link_oauth_client_secret: SecretStr | None = None
    link_publishable_key: SecretStr | None = None
    # Off: every purchase gets a test card, which pays for nothing. On: real money.
    link_live: bool = False
    # Optional: Keys. Off: nobody can save an API key here and no keys_ tool exists. On
    # (and with ENCRYPTION_KEY): each person can save API keys with the base URL each is
    # for, and assistants they turn Keys on for call those APIs through this server
    # without holding the key. See docs/keys.md before turning it on for other people.
    keys_enabled: bool = False
    # What a newly saved key may be used for per day (UTC), until its owner changes it.
    keys_daily_calls: int = Field(default=200, ge=1, le=10_000)
    # How long one call through a key may take, in seconds.
    keys_timeout_seconds: float = Field(default=20.0, ge=1.0, le=60.0)

    # The repository this deployment's code comes from: the "GitHub" links, and what the
    # Terminal installer installs botrbac from. A fork sets it to its own repository.
    source_repo_url: str = DEFAULT_SOURCE_REPO
    # Optional: the git tag, branch or commit the Terminal installer installs. Unset, a
    # Vercel deployment built from SOURCE_REPO_URL installs the commit it is running.
    terminal_install_ref: str | None = None
    # Off by default. On, the Terminal installer tries PyPI (`botrbac==X.Y.Z`) before git
    # when TERMINAL_INSTALL_REF is a release tag (vX.Y.Z) of the upstream repository. Turn
    # it on only once that release is on PyPI: whoever holds the `botrbac` name there
    # decides what such an install runs (docs/maintainers/releasing.md).
    terminal_install_from_pypi: bool = False
    # Set by Vercel for a deployment made from git ("Automatically expose System
    # Environment Variables", on by default). Never set these by hand.
    vercel_git_commit_sha: str | None = None
    vercel_git_provider: str | None = None
    vercel_git_repo_owner: str | None = None
    vercel_git_repo_slug: str | None = None

    redis_rest_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "redis_rest_url", "upstash_redis_rest_url", "kv_rest_api_url"
        ),
    )
    redis_rest_token: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "redis_rest_token", "upstash_redis_rest_token", "kv_rest_api_token"
        ),
    )
    # Vercel Marketplace Neon injects a pooled DATABASE_URL (or POSTGRES_URL).
    database_url: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("database_url", "postgres_url"),
    )

    max_bytes: int = Field(default=5 * 1024 * 1024, ge=1024, le=50 * 1024 * 1024)
    max_chars: int = Field(default=100_000, ge=1000, le=2_000_000)
    # How long a file a paired person sent is held for its recipient to save to their own
    # Drive. After this it is deleted here; a saved copy in their Drive stays.
    drop_hold_hours: int = Field(default=24, ge=24, le=168)
    # Largest file a person may send from the dashboard (in pieces, each under Vercel's
    # 4.5 MB request limit). An assistant's send_file keeps the MAX_BYTES limit.
    drop_max_mb: int = Field(default=20, ge=1, le=100)
    # With a Vercel Blob store connected, held files go there. These keep them inside the
    # free (Hobby) Blob tier: 2,000 uploads a month and 1 GB stored. Going over turns Blob
    # off for 30 days, so the defaults leave room. Raise them on a paid plan.
    drop_blob_monthly_uploads: int = Field(default=1500, ge=10, le=10_000_000)
    drop_blob_storage_mb: int = Field(default=800, ge=16, le=10_000_000)
    # Read PDF and Office files in a separate process with hard memory and CPU limits.
    # Turn off only where the host does not allow starting a process.
    extract_isolation: bool = True
    # Address-space limit for that process, in MB.
    extract_memory_mb: int = Field(default=768, ge=256, le=8192)
    scope_cache_ttl: float = Field(default=60.0, ge=0, le=3600)
    # How long the allowlist is cached per instance; bounds how fast a revoke takes effect.
    allowlist_cache_ttl: float = Field(default=2.0, ge=0, le=10)

    # Browser key and Cloud project number for the Google Picker. Both are public
    # in the signed-in page (restrict the key by HTTP referrer). Not required to boot.
    google_picker_api_key: str | None = None
    google_cloud_project_number: str | None = None

    # Fixed-window counters. Login is per address (IPv6 per /64). /mcp is per connection
    # (OAuth app or API_TOKENS entry); refused bearers are counted per address. High
    # defaults so normal use is unaffected.
    login_rate_limit: int = Field(default=30, ge=1, le=10_000)
    login_rate_window_seconds: int = Field(default=600, ge=1, le=86_400)
    mcp_rate_limit: int = Field(default=300, ge=1, le=100_000)
    # /mcp calls all of one person's connections may make together in the same window. Never
    # less than one connection may (server.py takes the larger).
    mcp_account_rate_limit: int = Field(default=1200, ge=1, le=1_000_000)
    # Dashboard requests one signed-in account may make a minute, all its browsers together.
    dashboard_rate_limit: int = Field(default=240, ge=1, le=100_000)
    # On (the default): an unsigned allowlist, app or pairing record is ignored. Set it
    # to 0 only on an older deployment, until /admin has signed the records from before.
    require_signed_records: bool = True
    # Access requests one connected app may have waiting for the person at once.
    max_pending_requests: int = Field(default=50, ge=1, le=300)
    mcp_rate_window_seconds: int = Field(default=60, ge=1, le=86_400)
    # Terminal activity rows are kept this many days, and at most this many per person
    # (whichever comes first). The Activity page shows the newest 2,000; exports have all.
    terminal_activity_days: int = Field(default=180, ge=1, le=3650)
    terminal_activity_max_rows: int = Field(default=20_000, ge=100, le=1_000_000)
    # Rows stored from one terminal per UTC day. Past it, its uploads get 429 and the rows
    # wait on the computer, so one terminal cannot flush the person's whole log.
    terminal_activity_rows_per_day: int = Field(default=10_000, ge=100, le=10_000_000)

    @field_validator(
        "root_folder_id",
        "owner_email",
        "app_base_url",
        "contact_email",
        "redis_rest_url",
        "google_picker_api_key",
        "google_cloud_project_number",
        "google_oauth_client_id",
        "google_oauth_client_secret",
        "google_oauth_refresh_token",
        "session_secret",
        "encryption_key",
        "encryption_key_previous",
        "redis_rest_token",
        "database_url",
        mode="before",
    )
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("source_repo_url", mode="before")
    @classmethod
    def _check_source_repo(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return DEFAULT_SOURCE_REPO
        cleaned = clean_source_repo(value) if isinstance(value, str) else None
        if cleaned is None:
            raise ValueError(
                "SOURCE_REPO_URL must be a plain https repository address, such as "
                "https://github.com/you/botrbac (no user name, token, query or spaces)"
            )
        return cleaned

    @field_validator("terminal_install_ref", mode="before")
    @classmethod
    def _check_install_ref(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        cleaned = clean_install_ref(value) if isinstance(value, str) else None
        if cleaned is None:
            raise ValueError(
                "TERMINAL_INSTALL_REF must be a git tag, branch or commit (letters, digits "
                "and . _ / - only)"
            )
        return cleaned

    @field_validator(
        "vercel_git_commit_sha",
        "vercel_git_provider",
        "vercel_git_repo_owner",
        "vercel_git_repo_slug",
        mode="before",
    )
    @classmethod
    def _vercel_git_value(cls, value: object) -> object:
        # The host sets these, so an odd value is dropped, never a reason not to start.
        if not isinstance(value, str) or not _GIT_NAME.fullmatch(value.strip()):
            return None
        return value.strip()

    @field_validator("contact_email")
    @classmethod
    def _plain_address(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not re.fullmatch(r"[^@\s<>\"']+@[^@\s<>\"']+\.[^@\s<>\"']+", value):
            raise ValueError("CONTACT_EMAIL must be one plain email address")
        return value

    @field_validator("root_folder_id")
    @classmethod
    def _check_root(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not _DRIVE_ID.fullmatch(value):
            raise ValueError("ROOT_FOLDER_ID does not look like a Google Drive folder ID")
        return value

    @field_validator("allowed_emails", mode="before")
    @classmethod
    def _parse_allowed_emails(cls, value: object) -> object:
        if value is None:
            return frozenset()
        if isinstance(value, str):
            if not value.strip():
                return frozenset()
            emails: set[str] = set()
            for chunk in value.split(","):
                email = chunk.strip().lower()
                if not email:
                    continue
                if not _EMAIL.fullmatch(email):
                    raise ValueError(
                        f"ALLOWED_EMAILS entry {chunk.strip()!r} is not an email address"
                    )
                emails.add(email)
            return frozenset(emails)
        return value

    @field_validator(
        "smtp_host",
        "smtp_username",
        "smtp_password",
        "notify_from",
        "vapid_public_key",
        "vapid_private_key",
        "vapid_subject",
        mode="before",
    )
    @classmethod
    def _blank_mail_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("smtp_host")
    @classmethod
    def _check_smtp_host(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().lower()
        if not _HOST_NAME.fullmatch(value):
            raise ValueError("must be a host name, without a scheme or port")
        return value

    @field_validator("owner_email", "notify_from")
    @classmethod
    def _check_email(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().lower()
        if not _EMAIL.fullmatch(value):
            raise ValueError("must be an email address")
        return value

    @field_validator("google_cloud_project_number")
    @classmethod
    def _check_project_number(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not _PROJECT_NUMBER.fullmatch(value):
            raise ValueError(
                "GOOGLE_CLOUD_PROJECT_NUMBER must be the project number: 6 to 20 digits, shown "
                "on Google Cloud's Dashboard under Project info (not the project ID)"
            )
        return value

    @field_validator("google_picker_api_key")
    @classmethod
    def _check_picker_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if len(value) < 10 or any(ch.isspace() for ch in value):
            raise ValueError("GOOGLE_PICKER_API_KEY does not look like an API key")
        return value

    @field_validator("app_base_url")
    @classmethod
    def _check_base_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().rstrip("/")
        if value and "://" not in value:
            raise ValueError(
                "APP_BASE_URL needs https:// (or http:// for localhost) at the start, "
                "for example https://rbac.example.com or http://localhost:8000"
            )
        scheme, _, rest = value.partition("://")
        authority, slash, path = rest.partition("/")
        # Written the way a browser sends it in Origin (lower-case scheme and host, no
        # default port), so every exact Origin and resource comparison matches.
        scheme = scheme.lower()
        authority = authority.lower()
        default_port = {"https": ":443", "http": ":80"}.get(scheme)
        if default_port and authority.endswith(default_port):
            authority = authority.removesuffix(default_port)
        value = f"{scheme}://{authority}{slash}{path}"
        # Judge the host the way a browser finds it. `http://localhost:80@evil.example`
        # has userinfo, and its host is evil.example, not localhost; a backslash is a
        # slash to a browser. So refuse userinfo, a query, a fragment, a backslash and
        # anything unprintable outright rather than guessing which host is meant.
        if any(ch in value for ch in "@\\?#") or any(ord(ch) <= 32 for ch in value):
            raise ValueError(
                "APP_BASE_URL must be a plain https://host[:port][/path] address "
                "(no user name, query or fragment)"
            )
        parts = urlsplit(value)
        try:
            parts.port  # noqa: B018 - raises ValueError for a port that is not a number
        except ValueError:
            raise ValueError("APP_BASE_URL has a port that is not a number") from None
        host = parts.hostname or ""
        if parts.scheme == "https" and host:
            return value
        if parts.scheme == "http" and host in _LOCAL_HOSTS:
            return value
        raise ValueError("APP_BASE_URL must be https://... (http:// only for localhost)")

    @field_validator("database_url")
    @classmethod
    def _check_database_url(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        url = value.get_secret_value().strip()
        if not url.startswith(("postgres://", "postgresql://")):
            raise ValueError("DATABASE_URL must start with postgres:// or postgresql://")
        return SecretStr(url)

    @field_validator("redis_rest_url")
    @classmethod
    def _check_redis_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value.startswith("https://"):
            raise ValueError(f"the Redis REST URL ({REDIS_URL_NAMES}) must start with https://")
        return value

    @field_validator("session_secret")
    @classmethod
    def _check_session_secret(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and len(value.get_secret_value().strip()) < 32:
            raise ValueError("SESSION_SECRET must be at least 32 characters")
        return value

    @field_validator("link_publishable_key")
    @classmethod
    def _check_link_publishable_key(cls, value: SecretStr | None) -> SecretStr | None:
        # It travels in the address of Link's sign-in page, so a secret key pasted here by
        # mistake would be shown to browsers and logs.
        if value is not None and value.get_secret_value().strip().startswith(("sk_", "rk_")):
            raise ValueError(
                "LINK_PUBLISHABLE_KEY must be the publishable key (pk_...), never a secret "
                "key. Roll that secret key in Stripe if it was saved here"
            )
        return value

    @field_validator("encryption_key")
    @classmethod
    def _check_encryption_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        from cryptography.fernet import Fernet

        try:
            Fernet(value.get_secret_value().strip().encode())
        except (ValueError, TypeError):
            raise ValueError(
                "ENCRYPTION_KEY is not a usable key. In a settings file, delete the "
                "ENCRYPTION_KEY line and run `botrbac serve --init`, which writes a new one (it "
                "keeps values already set). Elsewhere, such as on Vercel, use the 44-character "
                "value that `uv run python scripts/make_secrets.py` prints"
            ) from None
        return value

    @field_validator("encryption_key_previous")
    @classmethod
    def _check_encryption_key_previous(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        from cryptography.fernet import Fernet

        keys = [key.strip() for key in value.get_secret_value().split(",") if key.strip()]
        try:
            for key in keys:
                Fernet(key.encode())
        except (ValueError, TypeError):
            keys = []
        if not keys:
            raise ValueError(
                "ENCRYPTION_KEY_PREVIOUS is not usable. It holds the ENCRYPTION_KEY value "
                "you replaced, exactly as it was (several are separated by commas). Remove "
                "it if you are not changing the key"
            )
        return value

    @field_validator("api_tokens", mode="before")
    @classmethod
    def _parse_tokens(cls, value: object) -> object:
        if value is None:
            return []
        if isinstance(value, str):
            return parse_api_tokens(value) if value.strip() else []
        return value

    # ---- derived ---------------------------------------------------------

    def sign_in_allowed(self, email: str) -> bool:
        """Open sign-in, unless ALLOWED_EMAILS is set. The admin is always allowed."""
        if not self.allowed_emails:
            return True
        allowed = set(self.allowed_emails)
        if self.owner_email:
            allowed.add(self.owner_email)
        return email in allowed

    @property
    def same_account(self) -> bool:
        """The MCP tools act as the signed-in user."""
        return True

    @property
    def mode(self) -> Literal["same_account"]:
        return "same_account"

    @property
    def oauth_client_configured(self) -> bool:
        return _secret_set(self.google_oauth_client_id) and _secret_set(
            self.google_oauth_client_secret
        )

    @property
    def notion_configured(self) -> bool:
        """Both Notion OAuth values are set (a placeholder such as REPLACE_WITH_... does
        not count) and there is a public address for Notion to send people back to."""
        return (
            _real_secret(self.notion_oauth_client_id)
            and _real_secret(self.notion_oauth_client_secret)
            and bool(self.app_base_url)
        )

    @property
    def notify_configured(self) -> bool:
        """Access request emails can be sent: a mail server, a From address, and a public
        address for the link in them."""
        return bool(self.smtp_host and self.notify_from and self.app_base_url)

    @property
    def push_configured(self) -> bool:
        """Browser push notifications can be sent: a VAPID key pair, a contact for the push
        services, and a public address for the page a notification opens. Whether the pair
        is valid is checked when the app is built (webpush.VapidKeys)."""
        return bool(
            self.vapid_public_key
            and _real_secret(self.vapid_private_key)
            and self.vapid_subject
            and self.app_base_url
        )

    @property
    def onedrive_configured(self) -> bool:
        """Both Microsoft OAuth values are set (not placeholders) and there is a public
        address for Microsoft to send people back to."""
        return (
            _real_secret(self.onedrive_oauth_client_id)
            and _real_secret(self.onedrive_oauth_client_secret)
            and bool(self.app_base_url)
        )

    @property
    def gmail_configured(self) -> bool:
        """Both Gmail OAuth values are set (not placeholders) and there is a public
        address for Google to send people back to."""
        return (
            _real_secret(self.gmail_oauth_client_id)
            and _real_secret(self.gmail_oauth_client_secret)
            and bool(self.app_base_url)
        )

    @property
    def keys_configured(self) -> bool:
        """KEYS_ENABLED is on and there is an ENCRYPTION_KEY to seal saved keys with, and
        a public address for approval links."""
        return self.keys_enabled and _real_secret(self.encryption_key) and bool(self.app_base_url)

    @property
    def link_configured(self) -> bool:
        """Link's three values are set (not placeholders), with an ENCRYPTION_KEY to seal the
        sign-in and sign the limits and purchases with, and a public address."""
        return (
            _real_secret(self.link_oauth_client_id)
            and _real_secret(self.link_oauth_client_secret)
            and _real_secret(self.link_publishable_key)
            and _real_secret(self.encryption_key)
            and bool(self.app_base_url)
        )

    @property
    def twitter_configured(self) -> bool:
        """Both X OAuth values are set (not placeholders) and there is a public address
        for X to send people back to."""
        return (
            _real_secret(self.twitter_oauth_client_id)
            and _real_secret(self.twitter_oauth_client_secret)
            and bool(self.app_base_url)
        )

    @property
    def deployed_commit(self) -> str | None:
        """The commit this deployment runs, when it was built from SOURCE_REPO_URL itself.

        A deployment built from another repository (a fork that left SOURCE_REPO_URL at
        its default, or a pull request from a fork) runs a commit that repository may
        not have, so it does not count: the installer could not fetch it."""
        sha = self.vercel_git_commit_sha or ""
        if not _COMMIT_SHA.fullmatch(sha):
            return None
        if (self.vercel_git_provider or "").lower() != "github":
            return None
        if not self.vercel_git_repo_owner or not self.vercel_git_repo_slug:
            return None
        built_from = f"https://github.com/{self.vercel_git_repo_owner}/{self.vercel_git_repo_slug}"
        return (
            sha if built_from.lower() == self.source_repo_url.removesuffix(".git").lower() else None
        )

    @property
    def install_ref(self) -> str | None:
        """What the Terminal installer is pinned to: TERMINAL_INSTALL_REF, else the
        commit this deployment runs, else nothing (the repository's default branch)."""
        return self.terminal_install_ref or self.deployed_commit

    @property
    def redis_configured(self) -> bool:
        return bool(self.redis_rest_url) and _secret_set(self.redis_rest_token)

    @property
    def postgres_configured(self) -> bool:
        return _secret_set(self.database_url)

    @property
    def postgres_url(self) -> str | None:
        if not self.postgres_configured or self.database_url is None:
            return None
        return self.database_url.get_secret_value()

    @property
    def env_bot_refresh_token(self) -> str | None:
        if _secret_set(self.google_oauth_refresh_token):
            assert self.google_oauth_refresh_token is not None
            return self.google_oauth_refresh_token.get_secret_value().strip()
        return None

    def missing_settings(self) -> list[str]:
        """Names of required phase-2 settings that are not set (never their values)."""
        checks = [
            ("GOOGLE_OAUTH_CLIENT_ID", _secret_set(self.google_oauth_client_id)),
            ("GOOGLE_OAUTH_CLIENT_SECRET", _secret_set(self.google_oauth_client_secret)),
            ("OWNER_EMAIL", self.owner_email is not None),
            ("APP_BASE_URL", self.app_base_url is not None),
            ("SESSION_SECRET", _secret_set(self.session_secret)),
            ("ENCRYPTION_KEY", _secret_set(self.encryption_key)),
            (REDIS_URL_NAMES, self.redis_rest_url is not None),
            (REDIS_TOKEN_NAMES, _secret_set(self.redis_rest_token)),
            # Drive access is per file, and Google's file picker is how files are added.
            ("GOOGLE_PICKER_API_KEY", self.google_picker_api_key is not None),
            ("GOOGLE_CLOUD_PROJECT_NUMBER", self.google_cloud_project_number is not None),
        ]
        missing = [name for name, ok in checks if not ok]
        if self.postgres_configured:
            missing = [name for name in missing if not name.startswith(_REDIS_PREFIXES)]
        return missing

    @model_validator(mode="after")
    def _signing_needs_a_key(self) -> "Settings":
        # Records are signed with a key made from ENCRYPTION_KEY. Without it nothing is
        # signed or checked, so asking for signed records explicitly must not quietly do
        # nothing. The default (on) applies only once a key is set.
        if (
            self.require_signed_records
            and "require_signed_records" in self.model_fields_set
            and self.encryption_key is None
        ):
            raise ValueError("REQUIRE_SIGNED_RECORDS needs ENCRYPTION_KEY to be set")
        if self.encryption_key_previous is not None and self.encryption_key is None:
            raise ValueError("ENCRYPTION_KEY_PREVIOUS needs ENCRYPTION_KEY to be set")
        return self

    def key_ring(self) -> "KeyRing | None":
        """ENCRYPTION_KEY with the keys it replaced, or None when it is not set."""
        from .store.wrappers import KeyRing

        if self.encryption_key is None:
            return None
        older = self.encryption_key_previous
        previous = tuple(older.get_secret_value().split(",")) if older is not None else ()
        return KeyRing(self.encryption_key.get_secret_value(), previous)

    def dashboard_missing(self) -> list[str]:
        """Settings the web dashboard cannot run without (Redis may fall back to memory).

        The picker settings are listed as missing but do not stop the dashboard: sign-in,
        Settings and Disconnect still have to work while they are being set up."""
        optional = (*_REDIS_PREFIXES, "GOOGLE_PICKER_", "GOOGLE_CLOUD_PROJECT_NUMBER")
        return [m for m in self.missing_settings() if not m.startswith(optional)]

    @property
    def secure_cookies(self) -> bool:
        return not (self.app_base_url or "").startswith("http://")

    @property
    def picker_configured(self) -> bool:
        return bool(self.google_picker_api_key and self.google_cloud_project_number)
