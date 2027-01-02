"""Wake-up webhooks: saving, moving, clearing and testing one, and the ping sent through
it when mail arrives. Keys are sealed with `wake.py`.

One part of `Mailbox` (see `mailbox.py`). The other two are pairing (`pairing.py`) and
mail (`mail.py`).

A ping tells its target when this person's assistants write to each other, and starts
whatever listens there. So an assistant may set its first wake-up on its own (the human is
told on the Inbox), but pointing one that exists somewhere else, or setting another after
one was removed, waits for the human's yes on the Activity page (Mailbox).
"""

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from ..events import MAIL
from ..jsontext import json_object
from ..store import KeyValueStore
from ..untrusted import MAX_NAME, safe_label
from ..wake import (
    SCHEMES,
    WakeSettings,
    approve_url,
    check_scheme_target,
    deliver,
    hint,
    open_record,
    seal_for_target,
    target_bound,
)
from .common import (
    _TOKEN_SHAPE,
    MESSAGE_TTL,
    MailboxError,
    _email,
    _host,
    _id,
    _key_carries,
    _same_target,
    _self_addr,
    _wake_error,
    _wake_http,
    by_tool,
    current_assistant,
    split_address,
)

logger = logging.getLogger(__name__)

# How long an assistant's request to change its wake-up waits for the human.
HOOK_ASK_TTL = 7 * 24 * 3600
# How long the Inbox shows that an assistant changed its wake-up.
HOOK_NOTE_TTL = 14 * 24 * 3600
# Their fields in `bridge:user:{email}`, next to the ids of the person's pairings.
HOOK_ASK = "wake-ask:"
HOOK_NOTE = "wake-note:"
# The field of the account-wide slot in the hashes kept per app.
ACCOUNT_SLOT = "account"


def _slot(owner: str) -> str:
    """An app's grant id from its hook slot (`email#grant`)."""
    return split_address(owner)[1] or ACCOUNT_SLOT


class WebhookMixin:
    # Set by `Mailbox.__init__` (mailbox.py).
    store: KeyValueStore
    wake: WakeSettings
    # The clock, from `Mailbox`.
    _now: Callable[[], float]
    _iso: Callable[..., str]
    _stamp: Callable[[Any], float]
    base_url: str
    # From `PairingMixin`, used only by `missing_wakeups` (which pairings are on).
    _link: Callable[[str], dict[str, Any] | None]
    _revoked: Callable[..., bool]
    _status: Callable[[dict[str, Any]], str]
    _user_link_ids: Callable[[str], list[str]]
    # From `MailMixin`, used only by `wake_late`.
    _message: Callable[[str], dict[str, Any] | None]
    # Set by events/feature.py: how an assistant hears of a message as an event, if it does.
    told: Callable[[str, str, str, str], str | None] | None

    def get_webhook(self, email: str, app: str | None = None) -> dict[str, Any]:
        """The wake-up hook this caller uses. `app` (dashboard only) picks a slot: "" for
        the account, or an app's grant id. Without it an assistant sees its own slot."""
        you = _email(email)
        if not self.wake.ready:
            return {"available": False, "configured": False, "enabled": False}
        owner = self._hook_owner(you, app)
        record = self._hook(owner)
        waiting = self._waiting_hook(you, owner)
        if record is None:
            return {
                "available": True,
                **waiting,
                "configured": False,
                "enabled": False,
                "url": None,
                "auth_scheme": None,
                "secret_hint": None,
                "last_error": None,
                "last_wake": None,
            }
        return {
            "available": True,
            **waiting,
            "configured": True,
            "enabled": bool(record.get("enabled")),
            "url": record.get("url"),
            "auth_scheme": record.get("scheme"),
            "secret_hint": record.get("hint"),
            "last_error": self.store.get(f"bridge:hookerr:{owner}"),
            "last_wake": self._last_wake(owner),
        }

    def set_webhook(
        self,
        email: str,
        url: str,
        sender_key: str | None = None,
        auth_scheme: str = "bearer",
        enabled: bool | None = None,
        app: str | None = None,
    ) -> dict[str, Any]:
        you = _email(email)
        if not self.wake.ready:
            raise MailboxError(
                "webhook_disabled", "Webhook wake-ups are turned off on this server."
            )
        scheme = (auth_scheme or "bearer").strip()
        if scheme not in SCHEMES:
            raise MailboxError(
                "invalid_input",
                "auth_scheme must be bearer, bearer_and_x_automation_key, or claude_routine.",
            )
        try:
            host, path, _address = approve_url(url, self.wake.allowlist, self.wake.lookup)
            check_scheme_target(scheme, host, path)
        except ValueError as exc:
            code = str(exc)
            if code == "webhook_host_not_allowed":
                raise MailboxError(
                    "webhook_host_not_allowed",
                    "That webhook host is not on the allowlist.",
                ) from None
            raise MailboxError(
                "invalid_webhook_url",
                "Use an https URL on an allowlisted host, with no user, query, or fragment. "
                "A claude_routine wake needs the routine's fire URL, "
                "https://api.anthropic.com/v1/claude_code/routines/<id>/fire, "
                "and that host only takes claude_routine.",
            ) from None
        except OSError:
            raise MailboxError(
                "invalid_webhook_url",
                "That webhook host did not resolve to a public address.",
            ) from None
        owner = self._hook_owner(you, app)
        current = self._hook(owner) or {}
        before = current
        mine = app is None and by_tool()
        # An assistant may not point a wake-up somewhere else by itself: that would send
        # the pings, and so when its human's assistants talk, to a place nobody agreed to.
        old_url = str(before.get("url") or self._hook_was(you, owner) or "")
        ask = mine and bool(old_url) and old_url.strip() != url.strip()
        key = (sender_key or "").strip()
        new_key = bool(key)
        if not key and current and not _key_carries(current, host, path, scheme):
            # Never carry a saved key to a different host (a Grok key must not reach
            # Anthropic, or the other way around), nor to another path on the same host:
            # a routine's token only starts that one routine, and a relay host serves
            # other people's paths too.
            current = {}
        saved_hint: str | None = hint(key) if key else current.get("hint")
        if not key and current.get("ciphertext") and current.get("nonce"):
            # The saved key, sealed again below for this URL and scheme. One that does not
            # open (changed in the store, or another key's) is not carried.
            try:
                key = open_record(current, self.wake.kek or b"", owner)
            except Exception:  # noqa: BLE001 - one that does not open is not carried
                key = ""
        if not key:
            raise MailboxError(
                "secret_required",
                "A sender key is required the first time you save a webhook.",
            )
        if not new_key and target_bound(current) and current.get("scheme") == scheme:
            # Same slot, scheme, host and path: the sealed key is kept as it is, so the
            # last result still describes this wake-up.
            sealed = {k: current[k] for k in ("ciphertext", "nonce", "bound")}
        else:
            sealed = seal_for_target(key, self.wake.kek or b"", owner, scheme, url.strip())
        record = {
            "url": url.strip(),
            "scheme": scheme,
            "hint": saved_hint,
            "enabled": current.get("enabled", True) if enabled is None else bool(enabled),
            # The key opens only for this slot, this scheme and this URL (wake.py).
            **sealed,
        }
        if ask:
            # The saved wake-up stays as it is until the human answers. One request per app:
            # a newer one replaces it, under a new id, so a yes is only ever for the target
            # the page showed.
            asked = {
                "id": _id("wake"),
                "at": self._iso(),
                "label": self._caller_label(),
                "record": record,
            }
            self.store.hset(f"bridge:user:{you}", HOOK_ASK + _slot(owner), json.dumps(asked))
            return self.get_webhook(you, app)
        self._put_hook(you, owner, current, record)
        if mine:
            if not before or before.get("url") != record["url"]:
                self._note_hook(you, owner, "set", host)
            elif bool(before.get("enabled")) != record["enabled"]:
                self._note_hook(you, owner, "on" if record["enabled"] else "paused", host)
        else:
            self._forget_hook_asks(you, owner)
        return self.get_webhook(you, app)

    def _put_hook(
        self, you: str, owner: str, current: dict[str, Any], record: dict[str, Any]
    ) -> None:
        self.store.set(f"bridge:hook:{owner}", json.dumps(record))
        self.store.delete(f"bridge:hookerr:{owner}")
        if not _same_target(current, record):
            # A new URL or key has not been tried yet; the old result is not about it.
            self.store.delete(f"bridge:hooklast:{owner}")
        self._index_hook(you, owner, present=True)

    # --- what an assistant changed, and what waits for the human ------------------------

    @staticmethod
    def _caller_label() -> str:
        assistant = current_assistant.get()
        return safe_label(assistant.label, MAX_NAME) if assistant is not None else ""

    def _hook_rows(self, kind: str, you: str) -> dict[str, dict[str, Any]]:
        """This person's live rows of one kind (HOOK_ASK or HOOK_NOTE), by slot. Old ones are
        dropped. They sit beside the pairings in `bridge:user:`, which is signed and which
        every page reads for its badge anyway."""
        key = f"bridge:user:{you}"
        ttl = HOOK_ASK_TTL if kind == HOOK_ASK else HOOK_NOTE_TTL
        rows: dict[str, dict[str, Any]] = {}
        for field, raw in self.store.hgetall(key).items():
            if not field.startswith(kind):
                continue
            slot = field.removeprefix(kind)
            try:
                row = json_object(raw)
                live = self._stamp(str(row["at"])) + ttl > self._now()
            except (ValueError, KeyError, TypeError):
                row, live = {}, False
            if live:
                rows[slot] = row
            else:
                self.store.hdel(key, field)
        return rows

    def _hook_was(self, you: str, owner: str) -> str | None:
        """The URL of the wake-up last removed from this slot, so removing one first is no
        way around the question."""
        key = f"bridge:hookwas:{you}"
        # Saved before 2026-12-26, a slot of an address with a "#" was named by all that
        # follows its first "#".
        return self.store.hget(key, _slot(owner)) or (
            self.store.hget(key, owner.partition("#")[2]) if "#" in you else None
        )

    def _note_hook(self, you: str, owner: str, what: str, host: str) -> None:
        """Tell the human what an assistant did to its wake-up: the host, never the path (it
        can be a secret). The latest change per assistant."""
        row = {"what": what, "host": host, "at": self._iso(), "label": self._caller_label()}
        self.store.hset(f"bridge:user:{you}", HOOK_NOTE + _slot(owner), json.dumps(row))

    def _forget_hook_asks(self, you: str, owner: str) -> None:
        self.store.hdel(f"bridge:user:{you}", HOOK_ASK + _slot(owner))
        self.store.hdel(f"bridge:hookwas:{you}", _slot(owner))

    def _waiting_hook(self, you: str, owner: str) -> dict[str, Any]:
        row = self._hook_rows(HOOK_ASK, you).get(_slot(owner))
        if row is None:
            return {}
        page = "/activity?tab=mailbox#wake-asks"
        return {
            "pending_approval": True,
            "pending_host": _host(str(row["record"]["url"])),
            "approval_url": f"{self.base_url}{page}" if self.base_url else page,
            "next_step": "Your human must approve the new wake-up address at approval_url. "
            "Until then nothing changes.",
        }

    def webhook_asks(self, email: str) -> list[dict[str, Any]]:
        """Dashboard only: wake-up changes that wait for this person, with both addresses."""
        you = _email(email)
        out: list[dict[str, Any]] = []
        for slot, row in self._hook_rows(HOOK_ASK, you).items():
            owner = _self_addr(you, slot) if slot != ACCOUNT_SLOT else you
            now = self._hook(owner)
            until = datetime.fromtimestamp(self._stamp(str(row["at"])) + HOOK_ASK_TTL, UTC)
            out.append(
                {
                    "id": str(row.get("id") or ""),
                    "app": "" if slot == ACCOUNT_SLOT else slot,
                    "label": safe_label(row.get("label"), MAX_NAME) or "An API token",
                    "at": row["at"],
                    "until": until.isoformat(),
                    "url": str(row["record"]["url"]),
                    "host": _host(str(row["record"]["url"])),
                    "now_url": str(now.get("url") or "") if now else None,
                    "now_host": _host(str(now.get("url") or "")) if now else None,
                }
            )
        return sorted(out, key=lambda row: str(row["at"]), reverse=True)

    def webhook_notes(self, email: str) -> list[dict[str, Any]]:
        """Dashboard only: what assistants changed about their own wake-ups lately."""
        rows = self._hook_rows(HOOK_NOTE, _email(email))
        return [{**row, "app": slot} for slot, row in rows.items()]

    def decide_webhook(self, email: str, app: str, ask_id: str, approve: bool) -> dict[str, Any]:
        """Dashboard only: the human's answer to one waiting change. `ask_id` is the one the
        page showed, so a newer request is never approved by an older page."""
        you = _email(email)
        owner = self._hook_owner(you, app)
        row = self._hook_rows(HOOK_ASK, you).get(_slot(owner))
        if row is None or not ask_id or row.get("id") != ask_id:
            raise MailboxError(
                "not_found",
                "That request is gone or was replaced by a newer one. Reload the page and "
                "look again.",
            )
        if approve:
            if not self.wake.ready:
                raise MailboxError(
                    "webhook_disabled", "Webhook wake-ups are turned off on this server."
                )
            record = row["record"]
            try:
                # The server's allowlist may have changed since it was asked for, and the
                # key must still open for exactly the address shown.
                approve_url(str(record["url"]), self.wake.allowlist, self.wake.lookup)
                open_record(record, self.wake.kek or b"", owner)
            except Exception:
                raise MailboxError(
                    "invalid_webhook_url",
                    "This server can no longer use that wake-up address. Deny it, or ask "
                    "the assistant to set it again.",
                ) from None
            self._put_hook(you, owner, self._hook(owner) or {}, record)
            self.store.hdel(f"bridge:hookwas:{you}", _slot(owner))
        self.store.hdel(f"bridge:user:{you}", HOOK_ASK + _slot(owner))
        return self.get_webhook(you, app)

    def clear_webhook(self, email: str, app: str | None = None) -> dict[str, Any]:
        you = _email(email)
        if not self.wake.ready:
            raise MailboxError(
                "webhook_disabled", "Webhook wake-ups are turned off on this server."
            )
        owner = self._hook_owner(you, app)
        before = self._hook(owner)
        # The last address is kept (`_hook_was`), also when this is called twice.
        self.store.hdel(f"bridge:user:{you}", HOOK_ASK + _slot(owner))
        if before and before.get("url"):
            url = str(before["url"])
            self.store.hset(f"bridge:hookwas:{you}", _slot(owner), url)
            if app is None and by_tool():
                self._note_hook(you, owner, "cleared", _host(url))
        self.store.delete(f"bridge:hook:{owner}")
        self.store.delete(f"bridge:hookerr:{owner}")
        self.store.delete(f"bridge:hooklast:{owner}")
        self._index_hook(you, owner, present=False)
        return self.get_webhook(you, app)

    def move_webhook(self, email: str, app: str, from_app: str = "") -> dict[str, Any]:
        """Dashboard only: give a saved hook to another app's slot. `from_app` is "" for
        the account-wide hook, or the app it sits on now. The key moves with it; nothing
        is re-entered."""
        you = _email(email)
        if not self.wake.ready:
            raise MailboxError(
                "webhook_disabled", "Webhook wake-ups are turned off on this server."
            )
        if not app:
            raise MailboxError("invalid_input", "Choose an assistant.")
        source = self._hook_owner(you, from_app)
        record = self._hook(source)
        if record is None:
            raise MailboxError("not_found", "There is no wake-up there to move.")
        owner = self._hook_owner(you, app)
        if owner == source:
            raise MailboxError("invalid_input", "It already belongs to that assistant.")
        if self._hook(owner) is not None:
            raise MailboxError(
                "invalid_state",
                "That assistant already has its own wake-up. Remove that one first, then "
                "give it this one.",
            )
        # The key is sealed for the slot it sits in, so it is sealed again for the new one.
        try:
            key = open_record(record, self.wake.kek or b"", source)
        except Exception:
            raise MailboxError(
                "invalid_state",
                "That wake-up’s key could not be read. Remove it and add it again.",
            ) from None
        sealed = seal_for_target(
            key,
            self.wake.kek or b"",
            owner,
            str(record.get("scheme") or "bearer"),
            str(record["url"]),
        )
        record = {**record, **sealed}
        self.store.set(f"bridge:hook:{owner}", json.dumps(record))
        self.store.delete(f"bridge:hookerr:{owner}")
        self._index_hook(you, owner, present=True)
        last = self.store.get(f"bridge:hooklast:{source}")
        if last:
            self.store.set(f"bridge:hooklast:{owner}", last, ex=MESSAGE_TTL)
        self.store.delete(f"bridge:hook:{source}")
        self.store.delete(f"bridge:hookerr:{source}")
        self.store.delete(f"bridge:hooklast:{source}")
        self._index_hook(you, source, present=False)
        return self.get_webhook(you, app)

    def _index_hook(self, you: str, owner: str, present: bool) -> None:
        grant = split_address(owner)[1]
        if grant is None:
            return
        if present:
            self.store.hset(f"bridge:hookapps:{you}", grant, "1")
        else:
            self.store.hdel(f"bridge:hookapps:{you}", grant)

    def _hook_owner(self, you: str, app: str | None = None) -> str:
        """Which webhook slot a call uses.

        Every connected app (OAuth grant) has its own slot, so one app's wake-up never
        replaces another's. The account-wide slot is left from when mail from other
        people existed; it is never woken now, and the dashboard only offers to move or
        remove a hook saved there. `app` is the dashboard's choice: "" for the account,
        else a grant.
        """
        if app is not None:
            if not app:
                return you
            if not _TOKEN_SHAPE.fullmatch(app):
                raise MailboxError("invalid_input", "Unknown app.")
            return _self_addr(you, app)
        assistant = current_assistant.get()
        return _self_addr(you, assistant.grant_id) if assistant is not None else you

    def _hook(self, email: str) -> dict[str, Any] | None:
        raw = self.store.get(f"bridge:hook:{email}")
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(parsed, dict):
            return None
        return self._bind_hook(email, raw, parsed)

    def _bind_hook(self, slot: str, raw: str, record: dict[str, Any]) -> dict[str, Any]:
        """Seal a key saved before keys were bound to their endpoint (or, older still, to
        their slot) for this slot and the URL and scheme it has now, once. From then on a
        change to the URL or scheme in the store leaves the key shut. If that cannot be
        done now the record is returned as it is and still works."""
        if target_bound(record) or not self.wake.kek:
            return record
        try:
            key = open_record(record, self.wake.kek, slot)
            sealed = seal_for_target(
                key, self.wake.kek, slot, str(record.get("scheme") or "bearer"), str(record["url"])
            )
        except Exception:  # noqa: BLE001 - the record works as it is
            return record
        bound = {**record, **sealed}
        swap = getattr(self.store, "replace", None) or self.store.swap
        if swap is None or not swap(f"bridge:hook:{slot}", raw, json.dumps(bound)):
            logger.warning("could not bind a wake-up key to its address yet")
            return record
        return bound

    def _maybe_wake(self, message: dict[str, Any], event: str = MAIL) -> dict[str, Any]:
        """Ping the recipient's wake-up hook(s) and say what happened, so the sender
        learns whether the other assistant is starting or will only see the mail when it
        next checks. `event` is the event that tells of it. The result names no URL, key or
        address."""
        email, grant = split_address(str(message["to"]))
        if self.told is not None and grant is not None:
            # An assistant that hears of it as an event is not woken a second time.
            how = self.told(email, grant, str(message["msg_id"]), event)
            if how is not None:
                return {"status": how}
        return self._ping(message)

    def _ping(self, message: dict[str, Any]) -> dict[str, Any]:
        if not self.wake.ready:
            return {"status": "off"}
        targets = self._wake_targets(str(message["to"]))
        if not targets:
            kind = "app" if split_address(str(message["to"]))[1] else "account"
            logger.warning("no wake-up is set for this mailbox (%s)", kind)
            return {"status": "no_wakeup"}
        outcomes: list[str] = []
        reason = ""
        for slot, record in targets:
            if not record.get("enabled") or not record.get("url"):
                outcomes.append("paused")
                continue
            # One mark per message and hook, so a retry does not ping a hook twice.
            suffix = "" if slot == message["to"] else f":{slot}"
            mark = f"bridge:woke:{message['msg_id']}{suffix}"
            held = self._claim_wake(mark)
            if held is not None:
                # Another call holds this ping: "sent" only once it succeeded ("1"); while
                # it is in flight the outcome is not known yet.
                outcomes.append("sent" if held == "1" else "pending")
                continue
            # Which slot, never the address or URL: "app" for one app's own, else "account".
            kind = "app" if split_address(slot)[1] else "account"
            try:
                status = deliver(self.wake, record, message, slot)
            except Exception as exc:
                self.store.delete(mark)
                logged = _wake_error(exc)
                logger.warning("mailbox wake-up failed (%s): %s", kind, logged)
                self._note_wake(slot, record, logged, http=_wake_http(exc))
                outcomes.append("failed")
                reason = reason or logged
            else:
                self.store.set(mark, "1", ex=MESSAGE_TTL)
                logger.warning("mailbox wake-up sent (%s)", kind)
                self._note_wake(slot, record, None, http=status)
                outcomes.append("sent")
        if "sent" in outcomes:
            return {"status": "sent"}
        if "failed" in outcomes:
            return {"status": "failed", "reason": reason}
        if "pending" in outcomes:
            return {"status": "pending"}
        return {"status": "paused"}

    def _claim_wake(self, mark: str) -> str | None:
        """Take the right to send this ping. None means this call holds it now; otherwise
        the other holder's mark ("pending" or "1"). A failed holder deletes its mark, so a
        missing mark is claimed again rather than read as success."""
        for _ in range(2):
            if self.store.set_if_absent(mark, "pending", ex=MESSAGE_TTL):
                return None
            held = self.store.get(mark)
            if held is not None:
                return held
        return "pending"

    # One mark per message for its wake-up and its mail event (events/due.py, webhooks.py).

    def wake_mark(self, msg_id: str) -> str | None:
        """ "1": this message has woken its reader. "pending": that is being tried."""
        return self.store.get(f"bridge:woke:{msg_id}")

    def claim_wake(self, msg_id: str) -> str | None:
        return self._claim_wake(f"bridge:woke:{msg_id}")

    def end_wake(self, msg_id: str, sent: bool) -> None:
        if sent:
            self.store.set(f"bridge:woke:{msg_id}", "1", ex=MESSAGE_TTL)
        else:
            self.store.delete(f"bridge:woke:{msg_id}")

    def wake_late(self, msg_id: str) -> None:
        """Send the wake-up that was held back, unless the message was read or its reader was
        woken meanwhile. A try that began minutes ago and never said how it went is over."""
        message = self._message(msg_id)
        if message is None or message.get("read_at"):
            return
        if self.wake_mark(msg_id) == "pending":
            self.end_wake(msg_id, sent=False)
        self._ping(message)

    def test_webhook(self, email: str, app: str | None = None) -> dict[str, Any]:
        """Dashboard only: send one ping to a saved hook now, so a person can see it work.
        The ping carries made-up ids; the assistant that wakes finds no new mail."""
        you = _email(email)
        if not self.wake.ready:
            raise MailboxError(
                "webhook_disabled", "Webhook wake-ups are turned off on this server."
            )
        owner = self._hook_owner(you, app)
        record = self._hook(owner)
        if record is None:
            raise MailboxError("not_found", "There is no wake-up there to test.")
        message = {
            "link_id": "test",
            "thread_id": "test",
            "msg_id": _id("test"),
            "created_at": self._iso(),
        }
        try:
            status = deliver(self.wake, record, message, owner)
        except Exception as exc:  # noqa: BLE001 - noted for the page
            logged = _wake_error(exc)
            self._note_wake(owner, record, logged, http=_wake_http(exc))
            return {"ok": False, "error": logged, "http": _wake_http(exc)}
        self._note_wake(owner, record, None, http=status)
        return {"ok": True, "http": status}

    def missing_wakeups(self, email: str) -> list[dict[str, Any]]:
        """Own-assistant pairings where one side has no working wake-up: mail sent to that
        assistant is stored but does not start it. One row per (link, assistant)."""
        you = _email(email)
        rows: list[dict[str, Any]] = []
        if not self.wake.ready:
            return rows
        for link_id in self._user_link_ids(you):
            link = self._link(link_id)
            if link is None or not link.get("same_account") or self._revoked(link_id):
                continue
            if self._status(link) != "active":
                continue
            for side, other in (("a", "b"), ("b", "a")):
                grant = link.get(f"grant_{side}")
                if not grant:
                    continue
                record = self._hook(_self_addr(you, str(grant)))
                if record is not None and record.get("enabled") and record.get("url"):
                    continue
                rows.append(
                    {
                        "link_id": link_id,
                        "grant_id": str(grant),
                        "assistant": link.get(f"label_{side}") or "Assistant",
                        "sender": link.get(f"label_{other}") or "Assistant",
                        "paused": record is not None,
                    }
                )
        return rows

    def _wake_targets(self, recipient: str) -> list[tuple[str, dict[str, Any]]]:
        """Which saved hook to ping for mail addressed to `recipient`.

        Mail only goes between one person's own assistants, addressed to `email#grant`,
        so the only hook is that app's own. Another app's hook would wake the wrong
        assistant (often the sender). The account-wide slot is never woken: it served mail
        from other people, which no longer exists.
        """
        if split_address(recipient)[1] is None:
            return []
        own = self._hook(recipient)
        return [(recipient, own)] if own is not None else []

    def _note_wake(
        self, email: str, used: dict[str, Any], error: str | None, http: int | None = None
    ) -> None:
        """Record the outcome only while the saved webhook is still the one we called."""
        current = self._hook(email)
        if current is None:
            return
        same = (
            current.get("url") == used.get("url")
            and current.get("ciphertext") == used.get("ciphertext")
            and current.get("nonce") == used.get("nonce")
        )
        if not same:
            return
        key = f"bridge:hookerr:{email}"
        if error is None:
            self.store.delete(key)
        else:
            self.store.set(key, error, ex=MESSAGE_TTL)
        last = {"at": self._iso(), "ok": error is None, "error": error, "http": http}
        if error is not None:
            # When it first failed, kept through the failures that follow, so the Inbox
            # tells the person once and not again for each message.
            before = self._last_wake(email) or {}
            last["since"] = last["at"] if before.get("ok", True) else before.get("since")
        self.store.set(f"bridge:hooklast:{email}", json.dumps(last), ex=MESSAGE_TTL)

    def wake_failures(self, email: str, apps: list[str]) -> list[dict[str, Any]]:
        """Dashboard only: the wake-ups of these apps (grant ids) whose last try failed, so
        mail for that assistant did not start it. The host only: the rest of the address
        can be a secret. A paused wake-up is not listed: pausing is a choice."""
        you = _email(email)
        rows: list[dict[str, Any]] = []
        if not self.wake.ready:
            return rows
        for app in apps:
            owner = _self_addr(you, app)
            record = self._hook(owner)
            last = self._last_wake(owner)
            if record is None or not record.get("enabled") or not record.get("url"):
                continue
            if last is None or last.get("ok"):
                continue
            rows.append(
                {
                    "app": app,
                    "host": _host(str(record["url"])),
                    "since": str(last.get("since") or last.get("at") or ""),
                    "at": str(last.get("at") or ""),
                    "error": str(last.get("error") or ""),
                    "http": last.get("http"),
                }
            )
        return rows

    def _last_wake(self, owner: str) -> dict[str, Any] | None:
        raw = self.store.get(f"bridge:hooklast:{owner}")
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None
