"""Services a signed-in person can connect, one consent step each.

Signing in (step 1) only proves who someone is. Each entry here is a separate,
explicit step 2: the person chooses **Connect**, Google (or later, another provider)
shows the wider permission, and the refresh token that comes back is stored for that
person. Google Drive is the first connection; Notion, OneDrive, X and Gmail are optional
(each offered only when its OAuth client is configured, see the notion/, onedrive/,
twitter/ and gmail/ packages).
Adding another service means adding an entry here, a token slot for it, and the tools
that use it; the sign-in step does not change.
"""

from collections.abc import Iterable
from dataclasses import dataclass, replace

from .drive_client import ACCEPTABLE_SCOPES, DRIVE_FILE_SCOPE
from .gmail.client import ALLOWED_SCOPES as GMAIL_ALLOWED_SCOPES
from .gmail.client import READONLY_SCOPE as GMAIL_READONLY_SCOPE
from .gmail.client import SCOPES as GMAIL_SCOPES
from .onedrive.client import ALLOWED_SCOPES as ONEDRIVE_ALLOWED_SCOPES
from .onedrive.client import REQUIRED_SCOPE as ONEDRIVE_REQUIRED_SCOPE
from .onedrive.client import SCOPES as ONEDRIVE_SCOPES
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
    """Who runs the consent screen: "google", "notion", "microsoft", "twitter" or "gmail"
    (Google too, with Gmail's own OAuth client)."""
    scopes: tuple[str, ...]
    """Scopes requested in addition to the sign-in scopes."""
    required_scope: str
    """A token without this scope is refused and not stored."""
    allowed_scopes: frozenset[str]
    """An allowlist: a token that carries any scope outside it is refused, revoked and
    not stored. Includes the sign-in scopes, which come back on the same token."""
    summary: str
    """One line on what connecting allows."""
    disclosure: str
    """Shown right before the connect button, as Google's policy asks."""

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
    disclosure=(
        "Google will ask you to let Bot RBAC see, edit, create, and delete only the "
        "specific Google Drive files you use with this app. That means files you pick in "
        "Google's file picker and files the app creates. Google keeps the rest of your "
        "Drive closed to Bot RBAC. An assistant still reaches only the items you allow."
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
    disclosure=(
        "Notion will ask which pages to share with Bot RBAC. Bot RBAC can read only those "
        "pages and what is inside them, and never edits Notion. An assistant still reaches "
        "only the pages you allow on Files."
    ),
)

# What Notion's card says on a deployment that turned page creation on
# (NOTION_ALLOW_CREATE). Shown in place of NOTION; everything else is the same.
NOTION_WITH_CREATE = replace(
    NOTION,
    summary="Only the Notion pages you pick: to read, and to add new pages under them.",
    disclosure=(
        "Notion will ask which pages to share with Bot RBAC. Bot RBAC can read only those "
        "pages and what is inside them. An assistant you let edit can also add a new page "
        "under one, or a new row to a database. Bot RBAC never changes or deletes existing "
        "Notion pages. An assistant still reaches only the pages you allow on Files."
    ),
)

ONEDRIVE = Connection(
    key="onedrive",
    name="OneDrive",
    provider="microsoft",
    scopes=ONEDRIVE_SCOPES,
    required_scope=ONEDRIVE_REQUIRED_SCOPE,
    allowed_scopes=ONEDRIVE_ALLOWED_SCOPES,
    summary="Only the OneDrive files and folders you allow.",
    disclosure=(
        "Microsoft will ask you to let Bot RBAC read and edit your OneDrive files and see "
        "your name. Microsoft can't limit that to some files, so Bot RBAC holds "
        "assistants to the files and folders you allow on Files. Only assistants you let "
        "edit can add files and folders there or change and rename what is inside; none "
        "can delete, move or share anything. Connect for reading only to give Bot RBAC "
        "read access alone."
    ),
)

TWITTER = Connection(
    key="twitter",
    name="X (Twitter)",
    provider="twitter",
    scopes=TWITTER_READ_SCOPES,
    required_scope="tweet.read",
    allowed_scopes=frozenset(TWITTER_READ_SCOPES),
    summary="Only the X accounts and lists you allow, and only to read.",
    disclosure=(
        "X will ask you to let Bot RBAC read posts, accounts and lists your X account can "
        "see. X can't limit that to some accounts, so Bot RBAC holds assistants to the "
        "accounts and lists you allow on Files. Bot RBAC never posts, likes, reposts, "
        "follows or sends messages."
    ),
)

# What X's card says on a deployment that turned posting on (TWITTER_ALLOW_POST). Shown
# in place of TWITTER; Connect X then also asks X for permission to post.
TWITTER_WITH_POST = replace(
    TWITTER,
    scopes=TWITTER_POST_SCOPES,
    allowed_scopes=frozenset(TWITTER_POST_SCOPES),
    summary="Only the X accounts and lists you allow: to read, and to post for you.",
    disclosure=(
        "X will ask you to let Bot RBAC read posts, accounts and lists your X account can "
        "see, and post for you. X can't limit reading to some accounts, so Bot RBAC holds "
        "assistants to the accounts and lists you allow on Files. Only assistants you let "
        "edit can post, as you, in public, and only once you turn posting on for them on "
        "Files. Bot RBAC never likes, reposts, follows, sends messages or deletes posts."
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
        disclosure=(
            "X will ask you to let Bot RBAC read posts, accounts and lists your X account "
            "can see, post, and like posts. X can't limit reading to some accounts, so Bot "
            "RBAC holds assistants to the accounts and lists you allow on Files. Only "
            f"assistants you let edit can {can}, as you, and only what you turn on for "
            "them on Files. Bot RBAC never follows, sends messages or deletes posts."
        ),
    )


GMAIL = Connection(
    key="gmail",
    name="Gmail",
    provider="gmail",
    scopes=GMAIL_SCOPES,
    required_scope=GMAIL_READONLY_SCOPE,
    allowed_scopes=GMAIL_ALLOWED_SCOPES,
    summary="Only the Gmail labels you allow; drafts only if you allow them.",
    disclosure=(
        "Google will ask you to let Bot RBAC read your email. Google can't limit that to "
        "some messages, so Bot RBAC holds assistants to the labels you allow on Files: "
        "label the mail they may read. Bot RBAC never sends, labels or deletes mail; you "
        "can later let assistants write drafts for you to send. Google shows a “Google "
        "hasn’t verified this app” screen first: this deployment's Gmail access is not "
        "verified by Google. Choose Advanced, then Go to the app, to continue."
    ),
)

CONNECTIONS: dict[str, Connection] = {
    c.key: c for c in (GOOGLE_DRIVE, NOTION, ONEDRIVE, TWITTER, GMAIL)
}


def get_connection(key: str | None) -> Connection | None:
    if not key:
        return None
    return CONNECTIONS.get(key)
