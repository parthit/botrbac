"""Which tools a connection is *shown*: only those for what this person actually has or uses.

An assistant reads the whole tool list into its context every time it connects, so a tool
that can only answer "Notion is not connected" costs every session and helps none. This
module says which features have nothing behind them for this person right now: a service
that is not connected, a mailbox with no second assistant, sharing with nobody paired.
`ScopedMCP.list_tools` leaves their tools out, the instructions leave out their text,
and `list_allowed` names them with what the human does to turn each one on.

Plans, the board, checkouts and wake-ups (TEAMWORK) are left out too until this person's
assistants use them, or the person ticks them for an app: they are for close work between
two assistants, and most who send each other messages never need them (TeamworkUse).

The same job on another service is not listed again: tool_families.py.

This is not a permission check, and must never become one. Whether a call is allowed is
`policy.check_permission` alone; a hidden tool that is called by name behaves exactly as
it did before it was hidden. So a store error here hides nothing: the list is then
everything the connection's level allows.

The reads are batched: the stored sign-ins in one round trip, a person's pairings in two,
the Vault's index and the sent files' index in one each, and only for the features this
connection could use at all.
"""

import copy
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .asks import ask_period
from .auth import Principal
from .bridge import Assistant, Mailbox, as_assistant
from .bridge.common import _parties, _self_addr
from .drops import DropBox
from .item_vault import ItemVault
from .policy import (
    APP_ONLY_TOOLS,
    ASK_TOOLS,
    ATTACHMENT_READ,
    ATTACHMENT_SEND,
    BOARD_TOOLS,
    CHECKOUT_TOOLS,
    FEATURE_TOOLS,
    GMAIL_DRAFT_TOOLS,
    GMAIL_TOOLS,
    GOOGLE_CALENDAR_TOOLS,
    GOOGLE_CALENDAR_WRITE_TOOLS,
    GUEST_TOOLS,
    GUEST_WRITE_TOOLS,
    HANDOFF_ALL,
    KEYS_TOOLS,
    LIST_ONLY_TOOLS,
    NOTION_TOOLS,
    NOTION_WRITE_TOOLS,
    ONEDRIVE_TOOLS,
    ONEDRIVE_WRITE_TOOLS,
    OUTLOOK_CALENDAR_TOOLS,
    OUTLOOK_DRAFT_TOOLS,
    OUTLOOK_EVENT_TOOLS,
    OUTLOOK_TOOLS,
    PLAN_TOOLS,
    TEAMWORK_ALL,
    TWITTER_TOOLS,
    TWITTER_WRITE_TOOLS,
    VAULT_SAVE_TOOLS,
    VAULT_TOOLS,
    WAKEUP_TOOLS,
    holds_permission,
    may_call,
    outside_its_role,
)
from .store import TokenVault
from .store.keys import (
    ACTIVITY_CHANGES_KEY,
    GMAIL_TOKEN_KEY,
    GOOGLE_CALENDAR_TOKEN_KEY,
    NOTION_TOKEN_KEY,
    ONEDRIVE_TOKEN_KEY,
    OUTLOOK_CALENDAR_TOKEN_KEY,
    OUTLOOK_TOKEN_KEY,
    TEAMWORK_USED_KEY,
    TWITTER_TOKEN_KEY,
)
from .store.protocol import KeyValueStore, Read, read_many

logger = logging.getLogger(__name__)

# Always listed: how the two pairing features below are started and followed.
PAIRING_TOOLS: frozenset[str] = frozenset({"request_link", "list_links"})
RECEIVED_TOOLS: frozenset[str] = frozenset(
    {"list_drops", "read_drop", "download_drop", "save_drop"}
)


@dataclass(frozen=True)
class Feature:
    key: str
    name: str
    tools: frozenset[str]
    gives: str
    # What the human does when nothing is set up, and the switch on an app's card that
    # turns the feature off for that app.
    set_up: str
    switch: str = ""


# The switch on an app's card for the four features below.
TEAMWORK_SWITCH = "Plans, board and checkouts"
TEAMWORK: dict[str, frozenset[str]] = {
    "plans": PLAN_TOOLS,
    "board": BOARD_TOOLS,
    "checkouts": CHECKOUT_TOOLS,
    "wakeups": WAKEUP_TOOLS,
}
TEAMWORK_TOOLS: frozenset[str] = frozenset().union(*TEAMWORK.values())

_CONNECT = "choose Connect {name} in Connections, under Services"

FEATURES: tuple[Feature, ...] = (
    Feature(
        "onedrive",
        "OneDrive",
        ONEDRIVE_TOOLS | ONEDRIVE_WRITE_TOOLS,
        "read (and with Read and edit, write) the OneDrive items they allow",
        _CONNECT.format(name="OneDrive"),
    ),
    Feature(
        "notion",
        "Notion",
        NOTION_TOOLS | NOTION_WRITE_TOOLS,
        "read the Notion pages they allow",
        _CONNECT.format(name="Notion"),
    ),
    Feature(
        "x",
        "X",
        TWITTER_TOOLS | TWITTER_WRITE_TOOLS,
        "read the X accounts and lists they allow",
        _CONNECT.format(name="X"),
        "X (Twitter)",
    ),
    Feature(
        "gmail",
        "Gmail",
        GMAIL_TOOLS | GMAIL_DRAFT_TOOLS,
        "read mail under the Gmail labels they allow",
        _CONNECT.format(name="Gmail"),
        "Gmail",
    ),
    Feature(
        "google_calendar",
        "Google Calendar",
        GOOGLE_CALENDAR_TOOLS | GOOGLE_CALENDAR_WRITE_TOOLS,
        "read events in the Google calendars they allow",
        _CONNECT.format(name="Google Calendar"),
        "Google Calendar",
    ),
    Feature(
        "outlook",
        "Outlook",
        OUTLOOK_TOOLS | OUTLOOK_DRAFT_TOOLS,
        "read mail in the Outlook folders they allow",
        _CONNECT.format(name="Outlook"),
        "Outlook",
    ),
    Feature(
        "outlook_calendar",
        "Outlook Calendar",
        OUTLOOK_CALENDAR_TOOLS | OUTLOOK_EVENT_TOOLS,
        "read events in the Outlook calendars they allow",
        _CONNECT.format(name="Outlook Calendar"),
        "Outlook Calendar",
    ),
    Feature(
        "keys",
        "Keys",
        KEYS_TOOLS,
        "call an API with a key they saved, without seeing it",
        "save an API key in Files, under Vault",
        "Keys",
    ),
    Feature(
        "vault",
        "Vault",
        VAULT_TOOLS | VAULT_SAVE_TOOLS,
        "read (or save) the secrets and small files they keep for assistants",
        "add an item in Files, under Vault",
        "Vault",
    ),
    Feature(
        "mailbox",
        "Mailbox",
        FEATURE_TOOLS["mailbox"] - PAIRING_TOOLS - TEAMWORK_TOOLS,
        "message their other assistants",
        "pair two of their own assistants: call request_link here, give the invite_code to "
        "the other assistant, and they approve the pair in Mailbox",
        "Message your other assistants",
    ),
    # What each gives is said once for the four (not_set_up).
    *(Feature(key, key, tools, "", "") for key, tools in TEAMWORK.items()),
    Feature(
        "people",
        "Shared with me",
        GUEST_TOOLS | GUEST_WRITE_TOOLS | frozenset({"send_file"}),
        "open what another person shares with them, and send that person a file",
        "pair with that person on Sharing (or with an invite_code from request_link); both "
        "people approve",
        "Shared with me",
    ),
    # Listed only while Ask is on for both people of a pairing (asks.py).
    Feature("ask", "Ask", ASK_TOOLS | LIST_ONLY_TOOLS, "", ""),
    # Listed once this person has a handoff, or let this app write one.
    Feature("handoffs", "Handoffs", HANDOFF_ALL, "", ""),
    # Files already sent to them stay reachable after a pairing ends.
    Feature("received", "Files sent to them", RECEIVED_TOOLS, "", ""),
)

_SIGN_INS: dict[str, tuple[str, Callable[[TokenVault], dict[str, str] | None]]] = {
    "onedrive": (ONEDRIVE_TOKEN_KEY, TokenVault.onedrive),
    "notion": (NOTION_TOKEN_KEY, TokenVault.notion),
    "x": (TWITTER_TOKEN_KEY, TokenVault.twitter),
    "gmail": (GMAIL_TOKEN_KEY, TokenVault.gmail),
    "google_calendar": (GOOGLE_CALENDAR_TOKEN_KEY, TokenVault.google_calendar),
    "outlook": (OUTLOOK_TOKEN_KEY, TokenVault.outlook),
    "outlook_calendar": (OUTLOOK_CALENDAR_TOKEN_KEY, TokenVault.outlook_calendar),
}


class _Fetched:
    """A store that already holds the answers to some reads, and passes on the rest. The
    code that decides what a record means (is this pairing on? is this sign-in theirs?)
    runs unchanged over records fetched in one round trip."""

    def __init__(self, store: Any, reads: list[Read]) -> None:
        self._store = store
        self._values = dict(zip(reads, read_many(store, reads), strict=True)) if reads else {}

    def get(self, key: str) -> str | None:
        if (key, None) in self._values:
            return self._values[(key, None)]
        value: str | None = self._store.get(key)
        return value

    def hget(self, key: str, field: str) -> str | None:
        if (key, field) in self._values:
            return self._values[(key, field)]
        value: str | None = self._store.hget(key, field)
        return value

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)


class TeamworkUse:
    """Which TEAMWORK features this person's assistants use, so that nobody who had plans,
    notes, held files or a wake-up loses their tools from the list.

    A feature counts from the first time it is found in use, and that is written down
    once (TEAMWORK_USED_KEY, in the person's own store): a hold that ended or a note that
    ran out does not take the tools away again. Use from before this was written down is
    found once, in the person's Activity."""

    def __init__(self, store: KeyValueStore, mailbox: Mailbox) -> None:
        self.store = store
        self.mailbox = mailbox

    def used(self, email: str, link_ids: list[str], grant_id: str | None = None) -> set[str]:
        """The TEAMWORK keys in use. `link_ids`: the active pairings of two of this
        person's own assistants. A wake-up counts for the app that has it."""
        you = email.strip().lower()
        box = self.mailbox.store
        raw = self.store.get(TEAMWORK_USED_KEY)
        noted: set[str] = set((raw or "").split(",")) & {"plans", "board", "checkouts"}
        found = set(noted)
        if raw is None:
            found |= self._in_activity()
        if "plans" not in found and any(box.lrange(f"bridge:plans:{i}", 0, 0) for i in link_ids):
            found.add("plans")
        if "board" not in found and any(box.hgetall(f"bridge:board:{i}") for i in link_ids):
            found.add("board")
        if "checkouts" not in found and box.hgetall(f"bridge:holds:{you}"):
            found.add("checkouts")
        if raw is None or found != noted:
            self.store.set(TEAMWORK_USED_KEY, ",".join(sorted(found)))
        if grant_id and box.get(f"bridge:hook:{_self_addr(you, grant_id)}"):
            found.add("wakeups")
        return found

    def used_by(self, email: str, grant_id: str | None = None) -> bool:
        """For the dashboard: whether this app's tools include any of them unasked."""
        own = []
        for link_id in self.mailbox._user_link_ids(email.strip().lower()):
            link = self.mailbox._link(link_id)
            if link and link.get("same_account") and self.mailbox._status(link) == "active":
                own.append(link_id)
        return bool(own and self.used(email, own, grant_id))

    def _in_activity(self) -> set[str]:
        found: set[str] = set()
        for raw in self.store.lrange(ACTIVITY_CHANGES_KEY, 0, -1):
            try:
                row = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict) and row.get("decision") == "allow":
                tool = row.get("tool")
                found |= {k for k in ("plans", "board", "checkouts") if tool in TEAMWORK[k]}
        return found


def _teamwork_listed(principal: Principal) -> bool:
    """Whether to list all of TEAMWORK for this app. Its owner ticked the switch, or it
    has none to tick: a named role and an API token keep what they always had."""
    if principal.grant_id is None or principal.agent_role is not None:
        return True
    return TEAMWORK_ALL not in principal.tools_off


class ToolListing:
    """What this person has set up. Every method reads the store (off the event loop)."""

    def __init__(
        self,
        vault: TokenVault,
        mailbox: Mailbox,
        drops: DropBox,
        item_vault: ItemVault | None,
        teamwork: TeamworkUse | None = None,
        ask_offered: bool = False,
    ) -> None:
        self.ask_offered = ask_offered
        self.vault = vault
        self.mailbox = mailbox
        self.drops = drops
        self.item_vault = item_vault
        self.teamwork = teamwork

    def missing(
        self, principal: Principal | None, registered: Callable[[str], bool]
    ) -> frozenset[str]:
        """The keys of the FEATURES with nothing behind them for this caller. Features the
        caller could not use anyway are not looked up. Empty when the store fails."""
        if principal is None:
            return frozenset()
        asked = {
            f.key
            for f in FEATURES
            if any(registered(tool) and may_call(principal, tool) for tool in f.tools)
        }
        try:
            return frozenset(asked - self._present(principal, asked))
        except Exception:
            logger.warning("could not read what is set up; listing every tool", exc_info=True)
            return frozenset()

    def _present(self, principal: Principal, asked: set[str]) -> set[str]:
        found: set[str] = {"vault"}  # listed only for an app whose own switch is on
        services = [key for key in _SIGN_INS if key in asked]
        if principal.handoffs or may_call(principal, "create_handoff"):
            found.add("handoffs")
        if services:
            vault = copy.copy(self.vault)
            vault.store = _Fetched(
                self.vault.store, [(_SIGN_INS[key][0], None) for key in services]
            )
            found |= {key for key in services if _SIGN_INS[key][1](vault)}
        if "keys" in asked and self.item_vault is not None:
            saved = self.item_vault.items()
            found |= {"keys"} if any(item.api is not None for item in saved) else set()
        teamwork = asked & set(TEAMWORK)
        if teamwork or asked & {"mailbox", "people", "received", "ask"}:
            own, people, asking = self._pairings(principal)
            found |= {"ask"} if asking and self.ask_offered else set()
            found |= {"mailbox"} if own else set()
            if own and teamwork:
                if self.teamwork is None or _teamwork_listed(principal):
                    found |= teamwork
                else:
                    found |= self.teamwork.used(principal.email or "", own, principal.grant_id)
            found |= {"people", "received"} if people else set()
            if "received" in asked and not people and self.drops.received(1):
                found.add("received")
        return found

    def _pairings(self, principal: Principal) -> tuple[list[str], bool, bool]:
        """This account's active pairings between two of its own assistants, whether
        it has one with another person, and whether Ask is on for one. Decided by the
        Mailbox's own rules."""
        if not principal.email:
            return [], False, False
        you = principal.email.strip().lower()
        ids = self.mailbox._user_link_ids(you)
        if not ids:
            return [], False, False
        reads: list[Read] = []
        for link_id in ids:
            reads += [
                (f"bridge:link:{link_id}", None),
                (f"bridge:revoked:{link_id}", None),
                (f"bridge:peer:{link_id}", None),
                (f"bridge:appr:{link_id}", "a"),
                (f"bridge:appr:{link_id}", "b"),
            ]
        box = copy.copy(self.mailbox)
        box.store = _Fetched(self.mailbox.store, reads)
        caller = (
            Assistant(
                principal.grant_id,
                principal.client_name or "Assistant",
                scoped=principal.agent_role is not None,
            )
            if principal.grant_id
            else None
        )
        own: list[str] = []
        people = asking = False
        with as_assistant(caller):
            for link_id in ids:
                link = box._link(link_id)
                if link is None or box._status(link) != "active":
                    continue
                # Also through a named role: it says that Ask is on, not with whom.
                asking = asking or ask_period(link) is not None
                # A named role sees only the pairings its own app is a side of.
                if you not in _parties(link, box._peer(link_id)) or not box._in_scope(link):
                    continue
                if link.get("same_account"):
                    own.append(link_id)
                else:
                    people = True
        return own, people, asking


def hidden_tools(missing: frozenset[str]) -> frozenset[str]:
    """The tools of the features in `missing`."""
    return frozenset().union(*(f.tools for f in FEATURES if f.key in missing))


def not_set_up(
    principal: Principal | None, missing: frozenset[str], registered: Callable[[str], bool]
) -> list[dict[str, str]]:
    """For list_allowed: each feature this server offers that this connection does not have
    now, what it is for, and what the human does to turn it on."""
    if principal is None:
        return []
    out: list[dict[str, str]] = []
    for feature in FEATURES:
        tools = [t for t in feature.tools if registered(t)]
        if not feature.gives or not tools:
            continue
        if principal.agent_role is not None and all(outside_its_role(principal, t) for t in tools):
            continue  # a named role never carries it, whatever is set up
        if principal.grant_id is None and set(tools) <= APP_ONLY_TOOLS:
            continue  # an API token never gets it
        if feature.switch and not any(may_call(principal, t) for t in tools):
            how = (
                f"Your human can turn on {feature.switch} for this app in Connections, "
                "under Assistants."
            )
            status = "off_for_this_app"
        elif feature.key in missing:
            how = f"Your human can {feature.set_up}."
            status = "not_set_up"
        else:
            continue
        out.append(
            {"feature": feature.name, "status": status, "lets_you": feature.gives, "how": how}
        )
    # Both are part of the Mailbox: said once that is on.
    if registered("send_message") and "mailbox" not in missing:
        if may_call(principal, "send_message"):
            out += _teamwork_off(principal, missing, registered)
        if _attachments_off(principal):
            out.append(
                {
                    "feature": "Files on messages",
                    "status": "off_for_this_app",
                    "lets_you": "send files with your messages, and open the ones you get",
                    "how": "Your human can turn on Send attachments and Open attachments for "
                    "this app in Connections, under Assistants.",
                }
            )
    return out


def _attachments_off(principal: Principal) -> bool:
    if not may_call(principal, "send_message") or principal.agent_role is not None:
        return False
    return principal.grant_id is not None and not (
        holds_permission(principal, ATTACHMENT_SEND) or holds_permission(principal, ATTACHMENT_READ)
    )


_TEAMWORK_GIVES = {
    "plans": "share work in several steps with another assistant",
    "board": "keep notes both of you read",
    "checkouts": "hold a Drive file so your human's other assistants do not change it",
    "wakeups": "be started when a message arrives",
}


def _teamwork_off(
    principal: Principal, missing: frozenset[str], registered: Callable[[str], bool]
) -> list[dict[str, str]]:
    """One entry for the TEAMWORK features that are not in this app's list."""
    mine = {k for k, ts in TEAMWORK.items() if any(registered(t) for t in ts)}
    usable = {k for k in mine if any(may_call(principal, t) for t in TEAMWORK[k])}
    unlisted = usable & missing
    gone = [k for k in TEAMWORK if k in (unlisted if usable else mine)]
    if not gone:
        return []
    how = f"Your human can turn on {TEAMWORK_SWITCH} for this app in Connections, under Assistants."
    if usable:
        how += " Nothing else is needed: a call by name already works ("
        how += ", ".join(sorted(t for k in gone for t in TEAMWORK[k] if may_call(principal, t)))
        how += ")."
    return [
        {
            "feature": TEAMWORK_SWITCH,
            "status": "not_listed" if usable else "off_for_this_app",
            "lets_you": "; ".join(_TEAMWORK_GIVES[k] for k in gone),
            "how": how,
        }
    ]
