"""What the dashboard pages are built from: `DashboardContext`, one per app, holding the
stores and services and answering "is this person connected" for the signed-in actor.

Also `is_drive_failure`, which tells a Google failure from one of ours when a page errors.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .access import PENDING_READY, AccessRequests
from .auth import current_actor
from .config import Settings
from .connections import CONNECTIONS, NOTION_WITH_CREATE, Connection, twitter_connection
from .drive_client import (
    BotNotConnectedError,
    DriveAccessError,
    DriveNotFoundError,
    LazyBotDriveClient,
    OwnerDriveClient,
)
from .errors import report_exception
from .gmail.client import can_draft
from .gmail.client import normalize_scopes as normalize_gmail_scopes
from .google_calendar.client import can_add_events
from .grants import GrantError, GrantService
from .humanize import assistant_names
from .limits import ANY_KEY, Limit, Limits
from .mcp_oauth import McpOAuth
from .oauth import OAuthClient
from .onedrive.service import can_write as onedrive_can_write
from .pages.common import FolderMemo, OwnerNotConnectedError
from .request_memo import DRIVE_SIGN_IN, recall
from .store import (
    AUDIENCE_LINKED,
    ActivityLog,
    Allowlist,
    KeyValueStore,
    TokenVault,
    read_many,
)
from .store.keys import HANDOFFS_USED_KEY, SHARED_LISTS_KEY


@dataclass
class DashboardContext:
    settings: Settings
    store: Any
    allowlist: Allowlist
    vault: TokenVault
    requests: AccessRequests
    activity: ActivityLog
    oauth: OAuthClient | None
    owner_drive_factory: Callable[[str], OwnerDriveClient]
    bot_drive: Any = None
    on_allowlist_change: Callable[[], None] = lambda: None
    mcp_oauth: McpOAuth | None = None
    directory: Any = None
    drive_router: Any = None
    mailbox: Any = None
    # Whether this person's assistants use plans, the board, checkouts or a wake-up
    # (tool_listing.TeamworkUse).
    teamwork: Any = None
    # The task list of a person's assistants, their alarms and their watches (tasks.py,
    # clocks.py, monitors.py).
    tasks: Any = None
    clocks: Any = None
    monitors: Any = None
    # This person's named roles (agent_roles.py). None hides the Roles section.
    agent_roles: Any = None
    # The list other people's assistants may read (external.py). None disables Sharing.
    ext_allowlist: Allowlist | None = None
    on_ext_change: Callable[[], None] = lambda: None
    # What paired people share with this person, across every source (shared_sources.py).
    # None hides the "Shared with me" pages.
    shared_with_me: Any = None
    # (caller email, file id) -> the paired person whose Sharing list covers that id,
    # including files inside a shared folder (ExternalShares.sharer_of).
    sharer_of: Callable[[str, str], str | None] | None = None
    # The first read by each paired person's assistant, shown on Overview.
    first_reads: Any = None
    # What assistants listen for (events/feature.py). None with EVENTS_ENABLED=0.
    events: Any = None
    # Items removed from Bot RBAC on Files (store.HiddenFiles). None keeps every item listed.
    hidden: Any = None
    # Notion (notion.NotionService), when its OAuth client is configured. None hides it.
    notion: Any = None
    # NOTION_ALLOW_CREATE: assistants that may edit can add Notion pages. Changes only
    # what the pages say about Notion; the tool itself is registered in tools/notion.py.
    notion_create: bool = False
    # OneDrive (onedrive.OneDriveService), when its OAuth client is configured.
    onedrive: Any = None
    # X (twitter.TwitterService), when its OAuth client is configured. None hides it.
    twitter: Any = None
    # Keys (apikeys.KeysService), when the deployment turned it on. None hides it.
    keys: Any = None
    # TWITTER_ALLOW_POST: assistants that may edit can post. Changes what the pages say
    # about X and which scopes Connect X asks for; the tool is registered in tools/.
    twitter_post: bool = False
    # TWITTER_ALLOW_ENGAGE: assistants that may edit can like and repost. Like
    # twitter_post, it changes the pages and the scopes Connect X asks for.
    twitter_engage: bool = False
    # Gmail (gmail.GmailService), when its OAuth client is configured. None hides it.
    gmail: Any = None
    # Google Calendar (google_calendar.CalendarService), when its OAuth client is configured.
    google_calendar: Any = None
    # Outlook email and Outlook Calendar (outlook/), when their OAuth client is configured.
    outlook: Any = None
    outlook_calendar: Any = None
    # The Vault (item_vault.ItemVault), when ENCRYPTION_KEY is set. None hides it.
    item_vault: Any = None
    # Files paired people send this person (drops.DropBox). None hides sending.
    drops: Any = None
    # One question and one answer between paired people (asks.Asks). None hides Ask.
    asks: Any = None
    # Organizations (orgs.Orgs), when ENCRYPTION_KEY is set. None hides them.
    orgs: Any = None
    # Work handed to another assistant (handoffs.service.Handoffs). None hides it.
    handoffs: Any = None
    # How much an assistant or a paired person may still do (limits.py).
    limits: Limits | None = None
    # Bot RBAC Terminal (terminal.TerminalFeature): roles for agents on people's own
    # computers. None leaves its pages out (tests that build a bare context).
    terminal: Any = None
    # Emails about new access requests (notify.RequestNotifier). None when no mail
    # server is set: Settings then shows nothing about them.
    notifier: Any = None
    # Browser push notifications (webpush.PushNotifier). None when VAPID keys are not set:
    # Settings then shows nothing about them.
    pusher: Any = None
    # The admin's message to everyone (site_notice.SiteNotice), and moving stored records
    # to a new ENCRYPTION_KEY (key_rotation.KeyRotation), only while an old one is set.
    notice: Any = None
    key_rotation: Any = None
    _owner_clients: dict[str, tuple[str, OwnerDriveClient]] = field(
        default_factory=dict, repr=False
    )
    # actor -> (refresh token, My Drive's folder id). The id never changes for an account,
    # so Files asks Drive once per connection instead of on every page load.
    _owner_roots: dict[str, tuple[str, str]] = field(default_factory=dict, repr=False)
    # How long Files remembers a folder's name and parent (pages/common.py FolderMemo).
    # 0 keeps nothing. server.py sets it to the scope guard's cache time, so what the
    # pages show is never older than what the assistants' checks act on.
    folder_memo_ttl: float = 0.0
    # actor -> (refresh token, that person's memo). Keyed like _owner_clients, so one
    # person's folder names never reach another, and a new connection starts empty.
    _folder_memos: dict[str, tuple[str, FolderMemo]] = field(default_factory=dict, repr=False)

    def actor_store(self) -> KeyValueStore:
        """The signed-in person's own store."""
        if self.directory is None:
            return self.store
        return self.directory.actor_store(strict=bool(self.settings.owner_email))

    def _admin_actor(self) -> bool:
        actor = current_actor.get()
        return not actor or actor == self.settings.owner_email

    def _stored_sign_in(self) -> dict[str, str] | None:
        """The signed-in person's stored Drive sign-in whatever its scopes, read once
        per request (request_memo.py): a page asks whether Drive is connected in several
        places. Writing or removing the sign-in drops it, and the next request reads it
        again."""
        actor = current_actor.get() or ""
        return recall((DRIVE_SIGN_IN, "record", actor), self.vault.stored_owner)

    def _drive_sign_in(self) -> dict[str, str] | None:
        """`vault.owner()`: the sign-in this server uses (drive.file only)."""
        return self.vault.usable(self._stored_sign_in())

    def owner_drive(self) -> OwnerDriveClient:
        return self.owner_drive_and_token()[0]

    def owner_drive_and_token(self) -> tuple[OwnerDriveClient, str]:
        """The signed-in person's Drive client and the refresh token it was built from."""
        record = self._drive_sign_in()
        if not record or not record.get("t"):
            raise OwnerNotConnectedError
        token = record["t"]
        actor = current_actor.get() or ""
        cached = self._owner_clients.get(actor)
        if cached is None or cached[0] != token:
            self._owner_clients[actor] = (token, self.owner_drive_factory(token))
        return self._owner_clients[actor][1], token

    def folder_memo(self, token: str) -> FolderMemo:
        """The signed-in person's folder memo for the connection `token` belongs to.
        Pass the token owner_drive_and_token() returned."""
        actor = current_actor.get() or ""
        kept = self._folder_memos.get(actor)
        if kept is None or kept[0] != token:
            kept = (token, FolderMemo(self.folder_memo_ttl))
            self._folder_memos[actor] = kept
        return kept[1]

    def forget_folders(self, email: str | None = None) -> None:
        """Drop what Files remembers about folders: for `email`, the signed-in person, or
        (with neither) everyone. Called when a Drive connection ends or is replaced."""
        actor = email if email is not None else current_actor.get()
        if actor:
            self._folder_memos.pop(actor, None)
        else:
            self._folder_memos.clear()

    def owner_root_id(self, drive: OwnerDriveClient, token: str) -> str | None:
        """My Drive's folder id for the signed-in person, or None while drive.file cannot
        open it yet (not cached then, so it shows up once the app may open My Drive).
        Pass what owner_drive_and_token() returned. The cache is keyed by the token, so a
        new connection (reconsent, another account) looks it up again."""
        actor = current_actor.get() or ""
        cached = self._owner_roots.get(actor)
        if cached is not None and cached[0] == token:
            return cached[1]
        try:
            root_id = str(drive.get_file("root", fields="id")["id"])
        except DriveNotFoundError:
            return None
        self._owner_roots[actor] = (token, root_id)
        return root_id

    def grants(self) -> GrantService:
        return GrantService(
            self.owner_drive,
            self.allowlist,
            self.requests,
            on_change=self.on_allowlist_change,
        )

    def ext_grants(self) -> GrantService:
        """Grant and revoke on the external list. Same checks as the own-bot list (the item
        must be in this person's Drive, not trashed, not My Drive's root; a shortcut adds
        its target). No Drive permission is created."""
        if self.ext_allowlist is None:
            raise GrantError("Sharing is not set up on this server.")
        return GrantService(
            self.owner_drive,
            self.ext_allowlist,
            self.requests,
            on_change=self.on_ext_change,
            audience=AUDIENCE_LINKED,
            audit_actions=("share_external", "unshare_external"),
        )

    def visible_root_folder_id(self) -> str | None:
        """The deployment root is the admin's folder. Other people do not see its id."""
        if self._admin_actor():
            return self.settings.root_folder_id
        return None

    def forget_drive(self, email: str | None = None) -> None:
        self.forget_folders(email)
        if isinstance(self.bot_drive, LazyBotDriveClient) and (
            email is None or email == self.settings.owner_email
        ):
            self.bot_drive.invalidate()
        if self.drive_router is not None:
            self.drive_router.invalidate(email)

    def bot_status(self) -> dict[str, Any]:
        """Which Google account the MCP tools act as, and where its token comes from."""
        if self._admin_actor() and self.settings.env_bot_refresh_token:
            return {"connected": True, "source": "env", "email": self.settings.owner_email}
        record = self._drive_sign_in() if self.vault.enabled else None
        if record and record.get("t"):
            return {"connected": True, "source": "owner", "email": record.get("email")}
        return {"connected": False, "source": None, "email": None}

    def owner_connected(self) -> bool:
        return bool(self.vault.enabled and self._drive_sign_in())

    def drive_connected(self) -> bool:
        """Step 2 is done: a Google Drive refresh token is stored for this person."""
        if not self.vault.enabled:
            return False
        record = self._drive_sign_in()
        return bool(record and record.get("t"))

    def drive_ended(self) -> bool:
        """Google refused to renew the stored Drive connection the last time it was used,
        so only connecting again fixes it (see drive_client.is_connection_ended)."""
        if not self.vault.enabled:
            return False
        return self.vault.owner_ended(self._drive_sign_in())

    def notion_record(self) -> dict[str, str] | None:
        """This person's stored Notion connection, when Notion is offered here."""
        if self.notion is None or not self.vault.enabled:
            return None
        return self.vault.notion()

    def onedrive_record(self) -> dict[str, str] | None:
        """This person's stored OneDrive connection, when OneDrive is offered here."""
        if self.onedrive is None or not self.vault.enabled:
            return None
        return self.vault.onedrive()

    def twitter_record(self) -> dict[str, str] | None:
        """This person's stored X connection, when X is offered here."""
        if self.twitter is None or not self.vault.enabled:
            return None
        return self.vault.twitter()

    def gmail_record(self) -> dict[str, str] | None:
        """This person's stored Gmail connection, when Gmail is offered here."""
        if self.gmail is None or not self.vault.enabled:
            return None
        return self.vault.gmail()

    def gmail_offered(self) -> bool:
        """Gmail is configured here (its OAuth client is set), so everyone who signs in has it."""
        return self.gmail is not None

    def google_calendar_record(self) -> dict[str, str] | None:
        """This person's stored Google Calendar connection, when it is offered here."""
        if self.google_calendar is None or not self.vault.enabled:
            return None
        return self.vault.google_calendar()

    def outlook_record(self, key: str = "outlook") -> dict[str, str] | None:
        """This person's Outlook email ("outlook") or calendar ("outlook_calendar")
        connection, when it is offered here and can still be used."""
        service = getattr(self, key)
        if service is None or not self.vault.enabled:
            return None
        record: dict[str, str] | None = service.record()
        return record

    def allowed_total(self, drive_count: int | None = None) -> int:
        """How many items the Allowed tab lists: Drive, plus OneDrive and Notion when offered."""
        total = len(self.allowlist.entries()) if drive_count is None else drive_count
        if self.onedrive is not None:
            total += len(self.onedrive.allowlist.entries())
        if self.notion is not None:
            total += len(self.notion.allowlist.entries())
        return total

    def assistant_names(self) -> dict[str, str]:
        """This person's assistants by tag, to say who an allowed item is open to."""
        grants = self.mcp_oauth.list_grants(current_actor.get()) if self.mcp_oauth else []
        return assistant_names(grants, [token.name for token in self.settings.api_tokens])

    def allowed_names(self) -> tuple[int, list[str]]:
        """How many items an assistant would get, and the names of the newest two."""
        drive = sorted(
            self.allowlist.entries().values(), key=lambda e: e.granted_at or "", reverse=True
        )
        return self.allowed_total(len(drive)), [e.name for e in drive if e.name][:2]

    def ready_extras(self, email: str) -> frozenset[str]:
        """The extras on the consent page that could do something today: a connected
        service, a saved key or Vault item, someone paired, another assistant. The page
        leaves out the rest (they stay off; Connections lists them all), so a person who
        wants one Drive folder is not asked about mail they never connected. A lookup
        that fails counts as ready: the page then asks, as it would have."""

        def others() -> bool:
            return self.mcp_oauth is not None and bool(self.mcp_oauth.list_grants(email))

        def paired() -> bool:
            return self.mailbox is not None and bool(self.mailbox.active_peers(email))

        checks: dict[str, Callable[[], bool]] = {
            "mailbox": others,
            "shared": paired,
            "x": lambda: self.twitter_record() is not None,
            "gmail": lambda: self.gmail_record() is not None,
            "google_calendar": lambda: self.google_calendar_record() is not None,
            "outlook": lambda: self.outlook_record() is not None,
            "outlook_calendar": lambda: self.outlook_record("outlook_calendar") is not None,
            "keys": lambda: self.keys is not None and bool(self.keys.saved()),
            "vault": lambda: self.item_vault is not None and bool(self.item_vault.items()),
            "tasks": others,
            "handoffs": lambda: others() or paired(),
        }
        ready = set()
        for name, check in checks.items():
            try:
                if check():
                    ready.add(name)
            except Exception as exc:  # noqa: BLE001 - see above
                report_exception(exc, where="consent extras")
                ready.add(name)
        return frozenset(ready)

    def nothing_allowed(self) -> bool:
        """Whether this person's assistants can open nothing at all yet."""
        return not self.allowed_total() and not self.visible_root_folder_id()

    def sources_in_use(self) -> frozenset[str]:
        """Which optional parts of Files this person uses: a connected service, or anything
        in the Vault. The others are listed under More services."""
        used = {
            "notion": lambda: self.notion_record() is not None,
            "onedrive": lambda: self.onedrive_record() is not None,
            "twitter": lambda: self.twitter_record() is not None,
            "gmail": lambda: self.gmail_record() is not None,
            "google_calendar": lambda: self.google_calendar_record() is not None,
            "outlook": lambda: self.outlook_record() is not None,
            "outlook_calendar": lambda: self.outlook_record("outlook_calendar") is not None,
            "vault": lambda: self.item_vault is not None and bool(self.item_vault.items()),
        }
        return frozenset(key for key, check in used.items() if check())

    def connection_rows(self) -> list[dict[str, Any]]:
        """Each connection offered here and whether this person has finished it."""
        rows = []
        for conn in CONNECTIONS.values():
            detail = None
            needs_reconnect = False
            # What the connection was not granted that could be asked for (X's in words).
            missing: list[str] = []
            account = ""
            if conn.provider == "notion":
                if self.notion is None:
                    continue
                record = self.notion_record()
                connected = record is not None
                if record and record.get("workspace_name"):
                    detail = f"Workspace: {record['workspace_name']}"
                needs_upgrade = False
                if self.notion_create:
                    conn = NOTION_WITH_CREATE
            elif conn.provider == "microsoft":
                if self.onedrive is None:
                    continue
                record = self.onedrive_record()
                connected = record is not None
                if record and record.get("account"):
                    detail = f"Account: {record['account']}"
                if record and not onedrive_can_write(record):
                    missing = ["edit"]
                needs_upgrade = False
            elif conn.provider == "gmail":
                if not self.gmail_offered():
                    continue
                record = self.gmail_record()
                connected = record is not None
                if record and record.get("email"):
                    detail = f"Mailbox: {record['email']}"
                if record and not can_draft(normalize_gmail_scopes(record.get("scp"))):
                    missing = ["drafts"]
                needs_upgrade = False
            elif conn.provider == "google_calendar":
                if self.google_calendar is None:
                    continue
                record = self.google_calendar_record()
                connected = record is not None
                if record and record.get("email"):
                    detail = f"Account: {record['email']}"
                if record and not can_add_events(normalize_gmail_scopes(record.get("scp"))):
                    missing = ["events"]
                needs_upgrade = False
            elif conn.provider == "outlook":
                service = getattr(self, conn.key)
                if service is None:
                    continue
                record = self.outlook_record(conn.key)
                connected = record is not None
                if record and record.get("account"):
                    detail = f"Account: {record['account']}"
                if record and not service.can_write(record):
                    missing = ["drafts" if conn.key == "outlook" else "events"]
                needs_upgrade = False
            elif conn.provider == "twitter":
                if self.twitter is None:
                    continue
                record = self.twitter_record()
                connected = record is not None
                if record and record.get("username"):
                    detail = f"Account: @{record['username']}"
                if record:
                    account = record.get("username") or ""
                    missing = self.twitter.missing(record)
                needs_upgrade = False
                conn = twitter_connection(self.twitter_post, self.twitter_engage)
            else:
                connected = self.drive_connected()
                # An older full-Drive (or unstamped) token is no longer used: the person
                # is not connected until they reconnect, which revokes it first.
                needs_upgrade = not connected and self.reconsent_needed()
                # Still stored, but Google refused to renew it the last time it was used.
                needs_reconnect = connected and self.drive_ended()
            rows.append(
                {
                    "connection": conn,
                    "connected": connected,
                    "needs_upgrade": needs_upgrade,
                    "needs_reconnect": needs_reconnect,
                    "missing": missing,
                    "account": account,
                    "detail": detail,
                }
            )
        return rows

    def unoffered_connections(self) -> list[Connection]:
        """The services this server could offer but doesn't (their app keys aren't set), so
        Connections can name them instead of leaving people to wonder."""
        offered = {
            "notion": self.notion is not None,
            "microsoft": self.onedrive is not None,
            "gmail": self.gmail_offered(),
            "google_calendar": self.google_calendar is not None,
            "twitter": self.twitter is not None,
            "outlook": self.outlook is not None,
        }
        return [c for c in CONNECTIONS.values() if not offered.get(c.provider, True)]

    def disconnect_drive(self) -> str | None:
        """Forget this person's Drive token, current or old. Returns it so Google can
        revoke it."""
        if not self.vault.enabled:
            self.vault.clear_owner()
            return None
        record = self.vault.owner() or self.vault.legacy_owner()
        token = record.get("t") if record else None
        self.vault.clear_owner()
        return token

    def revoke_legacy_drive(self, revoke: Callable[[str], bool]) -> bool | None:
        """Revoke an old full-Drive (or unstamped) token at Google, then delete it here.

        None when there is none. False when Google did not confirm: the token is kept so
        a later reconnect or the admin action can try again (it is never used meanwhile).
        A current drive.file token is left alone."""
        if not self.vault.enabled:
            return None
        record = self.vault.legacy_owner()
        if not record:
            return None
        if not revoke(record["t"]):
            return False
        # Only delete what was revoked: a reconnect may have stored a new token since.
        current = self.vault.legacy_owner()
        if current and current.get("t") == record["t"]:
            self.vault.clear_owner()
        return True

    def first_look(self) -> tuple[bool, bool, bool, bool]:
        """Whether this person's waiting requests are listed (AccessRequests.pending_count),
        whether they ever set a limit, ever had a handoff, and ever had a shared task list:
        one round trip, asked by every page."""
        keys = (PENDING_READY, ANY_KEY, HANDOFFS_USED_KEY, SHARED_LISTS_KEY)
        ready, limited, handed, listed = read_many(
            self.requests.store, [(key, None) for key in keys]
        )
        return ready is not None, limited is not None, handed is not None, listed is not None

    def limits_of(self, email: str) -> dict[str, Limit | None]:
        """The limits this person set, by who they are on. No store call without any."""
        return self._limits(email, self.first_look()[1]) if self.limits is not None else {}

    def _limits(self, email: str, limited: bool) -> dict[str, Limit | None]:
        return self.limits.read_all(email) if self.limits is not None and limited else {}

    def handoffs_of(self, email: str) -> list[dict[str, Any]]:
        """This person's handoffs. No store call of their own without any."""
        return self._handoffs(email, self.first_look()[2]) if self.handoffs is not None else []

    def _handoffs(self, email: str, handed: bool) -> list[dict[str, Any]]:
        return self.handoffs.list_for(email) if self.handoffs is not None and handed else []

    def shared_lists_of(self, email: str) -> list[dict[str, Any]]:
        """What of this person's shared task lists waits. No store call without any."""
        return self._shared_lists(email, self.first_look()[3]) if self.handoffs else []

    def _shared_lists(self, email: str, listed: bool) -> list[dict[str, Any]]:
        shared = self.handoffs.shared if self.handoffs is not None and listed else None
        return shared.glance(email) if shared is not None else []

    def waiting_here(self, email: str | None) -> int:
        """Requests, limits and handoffs that wait for this person."""
        from .pages.handoffs import waits  # the pages import this module
        from .pages.shared_list import list_waits

        ready, limited, handed, listed = self.first_look()
        waiting = self.requests.pending_count(ready)
        if not email:
            return waiting
        limits = self._limits(email, limited)
        # A limit on a handoff or a shared list waits as that one does.
        waiting += sum(
            1
            for name, limit in limits.items()
            if limit is not None and limit.waiting and not name.startswith(("handoff:", "list:"))
        )
        waiting += sum(1 for one in self._shared_lists(email, listed) if list_waits(one))
        return waiting + sum(1 for view in self._handoffs(email, handed) if waits(view))

    def reconsent_needed(self) -> bool:
        """True when an old sign-in is stored that this server no longer uses.

        That is a full-Drive token, or one saved before scopes were recorded. It is not
        used for anything; the person reconnects with per-file access, which revokes it.
        """
        if not self.vault.enabled:
            return False
        return self.vault.unused(self._stored_sign_in()) is not None


_GOOGLE_MODULES = ("googleapiclient", "google.auth", "google.oauth2", "httplib2")


def is_drive_failure(exc: BaseException) -> bool:
    """Whether an unexpected error came from talking to Google, as opposed to the store or
    a bug in this app. The store's clients wrap their network errors in their own types,
    so a bare OSError (a timeout, a reset, a TLS failure) is the Drive client's."""
    if isinstance(exc, DriveNotFoundError | DriveAccessError | BotNotConnectedError | OSError):
        return True
    module = type(exc).__module__ or ""
    return any(module == name or module.startswith(name + ".") for name in _GOOGLE_MODULES)
