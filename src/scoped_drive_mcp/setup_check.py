"""What a new copy of the site still needs, in the order to do it, with what to do for each.

The "Setup incomplete" page shows it, and `botrbac serve --check` prints it. Only names and
whether they are set: never a value."""

from __future__ import annotations

from dataclasses import dataclass

from .config import Settings

SELF_HOSTING = "https://github.com/parthit/botrbac/blob/main/docs/self-hosting.md"


@dataclass(frozen=True)
class SetupStep:
    # The variables the step sets, as they are written.
    names: tuple[str, ...]
    title: str
    todo: str
    # The section of docs/self-hosting.md that shows it.
    anchor: str
    done: bool
    # The site starts without it.
    optional: bool = False

    @property
    def url(self) -> str:
        return f"{SELF_HOSTING}#{self.anchor}"


_GOOGLE = "1-google-cloud-oauth-client-and-file-picker"
_STORAGE = "2-vercel-project-and-storage"
_VARIABLES = "3-environment-variables"


def setup_steps(settings: Settings, on_vercel: bool) -> list[SetupStep]:
    """Every step in the order that works, the finished ones too."""
    missing = settings.missing_settings()

    def is_set(*names: str) -> bool:
        return not any(m.startswith(names) for m in missing)

    base = settings.app_base_url or "https://<your site>"
    if on_vercel:
        storage_todo = (
            "In the Vercel project, open Storage and connect Upstash for Redis or Neon Postgres. "
            "Vercel adds the variables itself."
        )
    else:
        storage_todo = (
            "Set DATABASE_URL (Postgres) or the Upstash Redis pair. Without one the site works, "
            "and everything is lost when it stops."
        )
    return [
        SetupStep(
            ("APP_BASE_URL",),
            "The site’s address",
            "The address people will open, such as https://botrbac-you.vercel.app. "
            "On your own computer: http://localhost:8000. No path after it.",
            _VARIABLES,
            is_set("APP_BASE_URL"),
        ),
        SetupStep(
            ("OWNER_EMAIL",),
            "The admin",
            "Your own Google address. It is the only one that can open the admin page.",
            _VARIABLES,
            is_set("OWNER_EMAIL"),
        ),
        SetupStep(
            ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"),
            "Google sign-in",
            "In Google Cloud, open APIs & Services → Credentials and create an OAuth client ID of "
            f"the type Web application, with the redirect address {base}/auth/callback. Copy its "
            "client ID and client secret.",
            _GOOGLE,
            is_set("GOOGLE_OAUTH_"),
        ),
        SetupStep(
            ("SESSION_SECRET", "ENCRYPTION_KEY"),
            "The two secrets",
            "Make both with “uv run python scripts/make_secrets.py” in the source folder, or "
            "“botrbac serve --init”. Keep a copy of ENCRYPTION_KEY somewhere safe: without it, "
            "nothing that is stored can be read.",
            _VARIABLES,
            is_set("SESSION_SECRET", "ENCRYPTION_KEY"),
        ),
        SetupStep(
            ("DATABASE_URL", "KV_REST_API_URL", "KV_REST_API_TOKEN"),
            "A database",
            storage_todo,
            _STORAGE,
            settings.postgres_configured or settings.redis_configured,
            optional=not on_vercel,
        ),
        SetupStep(
            ("GOOGLE_PICKER_API_KEY", "GOOGLE_CLOUD_PROJECT_NUMBER"),
            "Google’s file picker",
            "In the same Google Cloud project, create an API key limited to the Google Picker API "
            "and to your site, and copy the project number from Project info. Nobody can add "
            "Drive files until both are set.",
            _GOOGLE,
            is_set("GOOGLE_PICKER_", "GOOGLE_CLOUD_PROJECT_NUMBER"),
            optional=True,
        ),
    ]
