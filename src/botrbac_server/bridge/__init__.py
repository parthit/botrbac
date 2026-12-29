"""Pairings between people, and the mailbox between one person's own assistants.

Tier: pairing with people is Beta; the mailbox and plans between your own assistants are
Experimental. Docs: docs/sharing.md.

Each person is their Google account. The record lives on the root key-value store
(global `bridge:` keys), not in one person's actor prefix.

A pairing between two people carries no messages. Once both humans approve it, each
person's assistants may read what the other put on their Sharing list. Messages only go
between one person's own assistants. With Ask (asks.py), off until both people turn it on,
one question and one answer cross too, each sent by a person: nothing their assistant
writes reaches yours unless they send it.

A same-account link pairs two assistants of one person (say Grok and Claude, both
signed in with the same Google account). Its sides are OAuth grants, not emails: mail
is addressed to `email#grant_id`, so each assistant has its own inbox. The human
approves it once.

The package is one `Mailbox` class assembled from five parts:

- `pairing.py`  (`PairingMixin`): links, invites, approvals, status, ending a pairing
- `mail.py`     (`MailMixin`): sending, inboxes, threads, read marks, purging, hourly limits
- `collab.py`   (`CollabMixin`): sending by name, requests and their states, who is around,
  the shared board, search, and a pairing's "work without asking" setting
- `plans.py`    (`PlansMixin`): work in several steps, handed from one assistant to the other
- `webhooks.py` (`WebhookMixin`): wake-up webhooks and the pings sent through them
- `attachments.py` (`AttachmentMixin`): files on messages, their checks, and reading them
- `mailbox.py`  (`Mailbox`): the constructor and the clock the three parts share
- `common.py`: constants, `MailboxError`, `Assistant`, untrusted-text wrapping, helpers

Everything the old single module defined is re-exported here.
"""

from .common import (
    _INJECTION,
    _INVITE_ALPHABET,
    _TAG,
    _TOKEN_SHAPE,
    DAY,
    HANDLING,
    HANDLING_ACT,
    HANDLING_ME,
    HOUR,
    INVITE_TTL,
    LINK_REQUESTS_PER_HOUR,
    MAX_BODY_BYTES,
    MESSAGE_TTL,
    PAGE_BODY_BYTES,
    PEER_MAIL_OFF,
    PEER_TTL,
    PER_LINK_PER_HOUR,
    PER_USER_PER_HOUR,
    UNTRUSTED_END,
    UNTRUSTED_START,
    Assistant,
    MailboxError,
    _check_body,
    _digest,
    _email,
    _from_assistant,
    _host,
    _id,
    _iso,
    _key_carries,
    _labels,
    _limit,
    _next_step,
    _parse_since,
    _parties,
    _pending_token,
    _retry,
    _same_target,
    _self_addr,
    _sent,
    _split_pending,
    _wake_error,
    _wake_http,
    _wake_view,
    as_assistant,
    current_assistant,
    neutralize,
    present_untrusted,
    preview_untrusted,
)
from .mailbox import Mailbox

__all__ = [
    "Assistant",
    "DAY",
    "HANDLING",
    "HANDLING_ACT",
    "HANDLING_ME",
    "HOUR",
    "INVITE_TTL",
    "LINK_REQUESTS_PER_HOUR",
    "MAX_BODY_BYTES",
    "PAGE_BODY_BYTES",
    "MESSAGE_TTL",
    "Mailbox",
    "MailboxError",
    "PEER_MAIL_OFF",
    "PEER_TTL",
    "PER_LINK_PER_HOUR",
    "PER_USER_PER_HOUR",
    "UNTRUSTED_END",
    "UNTRUSTED_START",
    "_INJECTION",
    "_INVITE_ALPHABET",
    "_TAG",
    "_TOKEN_SHAPE",
    "_check_body",
    "_digest",
    "_email",
    "_from_assistant",
    "_host",
    "_id",
    "_iso",
    "_key_carries",
    "_labels",
    "_limit",
    "_next_step",
    "_parse_since",
    "_parties",
    "_pending_token",
    "_retry",
    "_same_target",
    "_self_addr",
    "_sent",
    "_split_pending",
    "_wake_error",
    "_wake_http",
    "_wake_view",
    "as_assistant",
    "current_assistant",
    "neutralize",
    "present_untrusted",
    "preview_untrusted",
]
