"""Which tools a connection is *shown*: only those for what this person actually has.

An assistant reads the whole tool list into its context every time it connects, so a tool
that can only answer "Notion is not connected" costs every session and helps none. This
module says which features have nothing behind them for this person right now: a service
that is not connected, a mailbox with no second assistant, sharing with nobody paired.
`ScopedFastMCP.list_tools` leaves their tools out, the instructions leave out their text,
and `list_allowed` names them with what the human does to turn each one on.

This is not a permission check, and must never become one. Whether a call is allowed is
`policy.check_permission` alone; a hidden tool that is called by name behaves exactly as
it did before it was hidden. So a store error here hides nothing: the list is then
everything the connection's level allows.

The reads are batched: the stored sign-ins in one round trip, a person's pairings in two,
the Vault's index and the sent files' index in one each, and only for the features this
connection could use at all.
"""

import copy
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .auth import Principal
from .bridge import Assistant, Mailbox, as_assistant
from .bridge.common import _parties
from .drops import DropBox
from .item_vault import ItemVault
from .policy import (
    APP_ONLY_TOOLS,
    FEATURE_TOOLS,
    GMAIL_DRAFT_TOOLS,
    GMAIL_TOOLS,
    GUEST_TOOLS,
    GUEST_WRITE_TOOLS,
    KEYS_TOOLS,
    NOTION_TOOLS,
    NOTION_WRITE_TOOLS,
    ONEDRIVE_TOOLS,
    ONEDRIVE_WRITE_TOOLS,
    TWITTER_TOOLS,
    TWITTER_WRITE_TOOLS,
    VAULT_SAVE_TOOLS,
    VAULT_TOOLS,
    may_call,
    outside_its_role,
)
from .store import TokenVault
from .store.keys import (
    GMAIL_TOKEN_KEY,
    NOTION_TOKEN_KEY,
    ONEDRIVE_TOKEN_KEY,
    TWITTER_TOKEN_KEY,
)
from .store.protocol import Read, read_many

logger = logging.getLogger(__name__)

# Always listed: how the two pairing features below are started and followed.
PAIRING_TOOLS: frozenset[str] = frozenset({"request_link", "list_links"})
CHECKOUT_TOOLS: frozenset[str] = frozenset({"checkout", "checkin", "list_checkouts"})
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
        (FEATURE_TOOLS["mailbox"] - PAIRING_TOOLS) | CHECKOUT_TOOLS,
        "message their other assistants, share a board and plans, and hold files",
        "pair two of their own assistants: call request_link here, give the invite_code to "
        "the other assistant, and they approve the pair in Activity, Mailbox",
        "Message your other assistants",
    ),
    Feature(
        "people",
        "Shared with me",
        GUEST_TOOLS | GUEST_WRITE_TOOLS | frozenset({"send_file"}),
        "open what another person shares with them, and send that person a file",
        "pair with that person on Sharing (or with an invite_code from request_link); both "
        "people approve",
        "Shared with me",
    ),
    # Files already sent to them stay reachable after a pairing ends.
    Feature("received", "Files sent to them", RECEIVED_TOOLS, "", ""),
)

_SIGN_INS: dict[str, tuple[str, Callable[[TokenVault], dict[str, str] | None]]] = {
    "onedrive": (ONEDRIVE_TOKEN_KEY, TokenVault.onedrive),
    "notion": (NOTION_TOKEN_KEY, TokenVault.notion),
    "x": (TWITTER_TOKEN_KEY, TokenVault.twitter),
    "gmail": (GMAIL_TOKEN_KEY, TokenVault.gmail),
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


class ToolListing:
    """What this person has set up. Every method reads the store (off the event loop)."""

    def __init__(
        self,
        vault: TokenVault,
        mailbox: Mailbox,
        drops: DropBox,
        item_vault: ItemVault | None,
    ) -> None:
        self.vault = vault
        self.mailbox = mailbox
        self.drops = drops
        self.item_vault = item_vault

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
        if services:
            vault = copy.copy(self.vault)
            vault.store = _Fetched(
                self.vault.store, [(_SIGN_INS[key][0], None) for key in services]
            )
            found |= {key for key in services if _SIGN_INS[key][1](vault)}
        if "keys" in asked and self.item_vault is not None:
            saved = self.item_vault.items()
            found |= {"keys"} if any(item.api is not None for item in saved) else set()
        if asked & {"mailbox", "people", "received"}:
            own, people = self._pairings(principal)
            found |= {"mailbox"} if own else set()
            found |= {"people", "received"} if people else set()
            if "received" in asked and not people and self.drops.received(1):
                found.add("received")
        return found

    def _pairings(self, principal: Principal) -> tuple[bool, bool]:
        """Whether this account has an active pairing between two of its own assistants,
        and one with another person. Decided by the Mailbox's own rules."""
        if not principal.email:
            return False, False
        you = principal.email.strip().lower()
        ids = self.mailbox._user_link_ids(you)
        if not ids:
            return False, False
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
        own = people = False
        with as_assistant(caller):
            for link_id in ids:
                link = box._link(link_id)
                if link is None or box._status(link) != "active":
                    continue
                # A named role sees only the pairings its own app is a side of.
                if you not in _parties(link, box._peer(link_id)) or not box._in_scope(link):
                    continue
                if link.get("same_account"):
                    own = True
                else:
                    people = True
        return own, people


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
        # Checkouts have no switch of their own, so they say nothing about the Mailbox's.
        switched = [t for t in tools if t not in CHECKOUT_TOOLS]
        if feature.switch and not any(may_call(principal, t) for t in switched):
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
    return out
