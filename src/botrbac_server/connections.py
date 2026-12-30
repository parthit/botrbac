"""Services a signed-in person can connect, one consent step each.

Signing in (step 1) only proves who someone is. Each entry here is a separate,
explicit step 2: the person chooses **Connect**, Google (or later, another provider)
shows the wider permission, and the refresh token that comes back is stored for that
person. Google Drive is the first connection; Notion, OneDrive, X, Gmail, Google Calendar
and Outlook are optional (each offered only when its OAuth client is configured, see the
notion/, onedrive/, twitter/, gmail/, google_calendar/ and outlook/ packages).
Adding another service means adding an entry here, a token slot for it, and the tools
that use it; the sign-in step does not change.
"""

from collections.abc import Iterable
from dataclasses import dataclass, replace

from .drive_client import ACCEPTABLE_SCOPES, DRIVE_FILE_SCOPE
from .gmail.client import ALLOWED_SCOPES as GMAIL_ALLOWED_SCOPES
from .gmail.client import READONLY_SCOPE as GMAIL_READONLY_SCOPE
from .gmail.client import SCOPES as GMAIL_SCOPES
from .google_calendar.client import ALLOWED_SCOPES as GOOGLE_CALENDAR_ALLOWED_SCOPES
from .google_calendar.client import EVENTS_READ_SCOPE as GOOGLE_CALENDAR_READ_SCOPE
from .google_calendar.client import SCOPES as GOOGLE_CALENDAR_SCOPES
from .onedrive.client import ALLOWED_SCOPES as ONEDRIVE_ALLOWED_SCOPES
from .onedrive.client import REQUIRED_SCOPE as ONEDRIVE_REQUIRED_SCOPE
from .onedrive.client import SCOPES as ONEDRIVE_SCOPES
from .outlook.client import ALLOWED_SCOPES as OUTLOOK_ALLOWED_SCOPES
from .outlook.client import CALENDAR_READ, CALENDAR_SCOPES, MAIL_READ, MAIL_SCOPES
from .twitter.client import POST_SCOPES as TWITTER_POST_SCOPES
from .twitter.client import READ_SCOPES as TWITTER_READ_SCOPES
from .twitter.client import requested_scopes as twitter_scopes


@dataclass(frozen=True)
class Connection:
    key: str
    """URL-safe id, used in `/connect/{key}`."""
    name: str
    """What the person sees, e.g. "Google Drive"."""
    provider: str
    """Who runs the consent screen: "google", "notion", "microsoft", "twitter", "gmail"
    or "google_calendar" (Google too, each with an OAuth client of its own), or "outlook"
    (Microsoft too, with an app registration of its own, for both Outlook connections)."""
    scopes: tuple[str, ...]
    """Scopes requested in addition to the sign-in scopes."""
    required_scope: str
    """A token without this scope is refused and not stored."""
    allowed_scopes: frozenset[str]
    """An allowlist: a token that carries any scope outside it is refused, revoked and
    not stored. Includes the sign-in scopes, which come back on the same token."""
    summary: str
    """One line on what connecting allows."""
    facts: tuple[tuple[str, str], ...]
    """Shown right before the connect button, as Google's policy asks: short labelled
    rows (what the provider opens to Bot RBAC, what assistants get, what never happens)."""
    warning: str = ""
    """Something the person meets on the provider's side before its consent screen."""
    whole: str = ""
    """For a service that can't be limited on its own side: said on its card while it is
    connected, when `facts` no longer show."""

    def scopes_too_wide(self, granted: Iterable[str]) -> bool:
        """True when Google granted anything outside `allowed_scopes`."""
        return not set(granted) <= self.allowed_scopes


GOOGLE_DRIVE = Connection(
    key="google_drive",
    name="Google Drive",
    provider="google",
    scopes=(DRIVE_FILE_SCOPE,),
    required_scope=DRIVE_FILE_SCOPE,
    allowed_scopes=ACCEPTABLE_SCOPES,
    summary="Only the Google Drive files and folders you pick.",
    facts=(
        (
            "Google gives Bot RBAC",
            (
                "Only files you pick, and files Bot RBAC creates. Google words it as: "
                '"See, edit, create, '
                'and delete only the specific Google Drive files you use with this app".'
            ),
        ),
        (
            "Your assistants get",
            "Only the items you allow.",
        ),
    ),
)

NOTION = Connection(
    key="notion",
    name="Notion",
    provider="notion",
    # Notion has no scopes: its consent screen asks which pages to share instead.
    scopes=(),
    required_scope="",
    allowed_scopes=frozenset(),
    summary="Only the Notion pages you pick, and only to read.",
    facts=(
        (
            "Notion gives Bot RBAC",
            "Read access to the pages you share on Notion’s screen, and what is inside them.",
        ),
        (
            "Your assistants get",
            "Only the pages you allow on Files.",
        ),
        (
            "Bot RBAC never",
            "Edits Notion.",
        ),
    ),
)

# What Notion's card says on a deployment that turned page creation on
# (NOTION_ALLOW_CREATE). Shown in place of NOTION; everything else is the same.
NOTION_WITH_CREATE = replace(
    NOTION,
    summary="Only the Notion pages you pick: to read, and to add new pages under them.",
    facts=(
        (
            "Notion gives Bot RBAC",
            "The pages you share on Notion’s screen, and what is inside them.",
        ),
        (
            "Your assistants get",
            "Only the pages you allow on Files.",
        ),
        (
            "Assistants you let edit",
            "Can also add a new page under an allowed page, or a new row to a database.",
        ),
        (
            "Bot RBAC never",
            "Changes or deletes existing Notion pages.",
        ),
    ),
)

ONEDRIVE = Connection(
    key="onedrive",
    name="OneDrive",
    provider="microsoft",
    whole="Microsoft gives Bot RBAC your whole OneDrive. Your Allowed list is the only limit.",
    scopes=ONEDRIVE_SCOPES,
    required_scope=ONEDRIVE_REQUIRED_SCOPE,
    allowed_scopes=ONEDRIVE_ALLOWED_SCOPES,
    summary="Only the OneDrive files and folders you allow.",
    facts=(
        (
            "Microsoft gives Bot RBAC",
            (
                "Read and edit on your whole OneDrive, and your name. Microsoft can’t limit that "
                "to some files."
            ),
        ),
        (
            "Your assistants get",
            "Only the files and folders you allow on Files. That list is the only limit.",
        ),
        (
            "Assistants you let edit",
            "Can add files and folders there, and change and rename what is inside.",
        ),
        (
            "Bot RBAC never",
            "Deletes, moves or shares anything.",
        ),
        (
            "Read only",
            "Connect for reading only asks Microsoft for read access alone.",
        ),
    ),
)

TWITTER = Connection(
    key="twitter",
    name="X (Twitter)",
    provider="twitter",
    whole="X gives Bot RBAC all your X account can see. Your Allowed list is the only limit.",
    scopes=TWITTER_READ_SCOPES,
    required_scope="tweet.read",
    allowed_scopes=frozenset(TWITTER_READ_SCOPES),
    summary="Only the X accounts and lists you allow, and only to read.",
    facts=(
        (
            "X gives Bot RBAC",
            (
                "Reading posts, accounts and lists your X account can see. X can’t limit that to "
                "some accounts."
            ),
        ),
        (
            "Your assistants get",
            "Only the accounts and lists you allow on Files.",
        ),
        (
            "Bot RBAC never",
            "Posts, likes, reposts, follows or sends messages.",
        ),
    ),
)

# What X's card says on a deployment that turned posting on (TWITTER_ALLOW_POST). Shown
# in place of TWITTER; Connect X then also asks X for permission to post.
TWITTER_WITH_POST = replace(
    TWITTER,
    scopes=TWITTER_POST_SCOPES,
    allowed_scopes=frozenset(TWITTER_POST_SCOPES),
    summary="Only the X accounts and lists you allow: to read, and to post for you.",
    facts=(
        (
            "X gives Bot RBAC",
            (
                "Reading posts, accounts and lists your X account can see, and posting for you. X"
                " can’t limit reading to some accounts."
            ),
        ),
        (
            "Your assistants get",
            "Only the accounts and lists you allow on Files.",
        ),
        (
            "Assistants you let edit",
            "Can post, as you, in public, and only once you turn posting on for them on Files.",
        ),
        (
            "Bot RBAC never",
            "Likes, reposts, follows, sends messages or deletes posts.",
        ),
    ),
)


def twitter_connection(allow_post: bool, allow_engage: bool) -> Connection:
    """X's card for a deployment with these settings (TWITTER_ALLOW_POST,
    TWITTER_ALLOW_ENGAGE)."""
    if not allow_engage:
        return TWITTER_WITH_POST if allow_post else TWITTER
    scopes = twitter_scopes(allow_post, allow_engage)
    can = "post, like and repost" if allow_post else "like and repost"
    return replace(
        TWITTER,
        scopes=scopes,
        allowed_scopes=frozenset(scopes),
        summary=f"Only the X accounts and lists you allow: to read, and to {can} for you.",
        facts=(
            (
                "X gives Bot RBAC",
                (
                    "Reading posts, accounts and lists your X account can see, posting, and "
                    "liking posts. X can’t limit reading to some accounts."
                ),
            ),
            (
                "Your assistants get",
                "Only the accounts and lists you allow on Files.",
            ),
            (
                "Assistants you let edit",
                f"Can {can}, as you, and only what you turn on for them on Files.",
            ),
            (
                "Bot RBAC never",
                "Follows, sends messages or deletes posts.",
            ),
        ),
    )


GMAIL = Connection(
    key="gmail",
    name="Gmail",
    provider="gmail",
    whole="Google gives Bot RBAC all your email. The labels you allow are the only limit.",
    scopes=GMAIL_SCOPES,
    required_scope=GMAIL_READONLY_SCOPE,
    allowed_scopes=GMAIL_ALLOWED_SCOPES,
    summary="Only the Gmail labels you allow; drafts only if you allow them.",
    facts=(
        (
            "Google gives Bot RBAC",
            "Read access to your email. Google can’t limit that to some messages.",
        ),
        (
            "Your assistants get",
            "Only mail under the labels you allow on Files: label the mail they may read.",
        ),
        (
            "Drafts",
            "Only if you later allow them, for you to send yourself.",
        ),
        (
            "Bot RBAC never",
            "Sends, labels or deletes mail.",
        ),
    ),
    warning=(
        "Google first shows “Google hasn’t verified this app”: this deployment’s Gmail access"
        " is not verified by Google. To continue, choose Advanced, then Go to the app."
    ),
)

GOOGLE_CALENDAR = Connection(
    key="google_calendar",
    name="Google Calendar",
    provider="google_calendar",
    whole="Google gives Bot RBAC all your calendars. The ones you allow are the only limit.",
    scopes=GOOGLE_CALENDAR_SCOPES,
    required_scope=GOOGLE_CALENDAR_READ_SCOPE,
    allowed_scopes=GOOGLE_CALENDAR_ALLOWED_SCOPES,
    summary="Only the Google calendars you allow; new events only if you allow them.",
    facts=(
        (
            "Google gives Bot RBAC",
            "Read access to the events in all your calendars. Google can’t limit that to some.",
        ),
        (
            "Your assistants get",
            "Only the calendars you allow on Files. Private events show as busy, without details.",
        ),
        (
            "New events",
            "Only if you later allow them, and only in calendars you own.",
        ),
        (
            "Bot RBAC never",
            "Invites anyone, answers invitations, or changes or deletes an event.",
        ),
    ),
    warning=(
        "Google may first show “Google hasn’t verified this app”: this deployment’s Calendar"
        " access may not be verified by Google. To continue, choose Advanced, then Go to the app."
    ),
)

OUTLOOK = Connection(
    key="outlook",
    name="Outlook",
    provider="outlook",
    whole="Microsoft gives Bot RBAC all your email. The folders you allow are the only limit.",
    scopes=MAIL_SCOPES,
    required_scope=MAIL_READ,
    allowed_scopes=OUTLOOK_ALLOWED_SCOPES,
    summary="Only email in the Outlook folders you allow; drafts only if you allow them.",
    facts=(
        (
            "Microsoft gives Bot RBAC",
            "Read access to your email, and your name. Microsoft can’t limit that to some folders.",
        ),
        (
            "Your assistants get",
            "Only mail in the folders you allow on Files.",
        ),
        (
            "Drafts",
            "Only if you later allow them, for you to send yourself.",
        ),
        (
            "Bot RBAC never",
            "Sends, moves or deletes mail.",
        ),
    ),
)

OUTLOOK_CALENDAR = Connection(
    key="outlook_calendar",
    name="Outlook Calendar",
    provider="outlook",
    whole=(
        "Microsoft gives Bot RBAC all your calendars. The calendars you allow are the only limit."
    ),
    scopes=CALENDAR_SCOPES,
    required_scope=CALENDAR_READ,
    allowed_scopes=OUTLOOK_ALLOWED_SCOPES,
    summary="Only the Outlook calendars you allow; adding events only if you allow it.",
    facts=(
        (
            "Microsoft gives Bot RBAC",
            (
                "Read access to your calendars, and your name. Microsoft can’t limit that to some "
                "calendars."
            ),
        ),
        (
            "Your assistants get",
            "Only the calendars you allow on Files, and only the times of private events.",
        ),
        (
            "Adding events",
            "Only if you later allow it, and never with guests.",
        ),
        (
            "Bot RBAC never",
            "Changes or deletes events, or invites anyone.",
        ),
    ),
)

CONNECTIONS: dict[str, Connection] = {
    c.key: c
    for c in (
        GOOGLE_DRIVE,
        NOTION,
        ONEDRIVE,
        TWITTER,
        GMAIL,
        GOOGLE_CALENDAR,
        OUTLOOK,
        OUTLOOK_CALENDAR,
    )
}


def get_connection(key: str | None) -> Connection | None:
    if not key:
        return None
    return CONNECTIONS.get(key)
