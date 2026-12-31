"""Mail between one person's own assistants: sending and replying (with idempotency
keys), inboxes, threads, read marks, purging, and the hourly limits.

One part of `Mailbox` (see `mailbox.py`). The other two are pairing (`pairing.py`) and
wake-up webhooks (`webhooks.py`).
"""

import json
import logging
import threading
from collections.abc import Callable
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from ..events import MAIL, Emit
from ..jsontext import texts
from ..store import KeyValueStore, parse_inbox_token
from ..untrusted import MAX_NAME, safe_label
from .attachments import (
    MAX_BODY_BYTES,
    OVERFLOW_MODES,
    OVERFLOW_NAME,
    AttachmentRights,
    Prepared,
    overflow_note,
    prepare,
    split_overflow,
)
from .common import (
    _TOKEN_SHAPE,
    HANDLING,
    HANDLING_MIXED,
    HOUR,
    LINK_INDEX_TRIM,
    LINK_REQUESTS_PER_HOUR,
    MAX_WAIT_SECONDS,
    MESSAGE_TTL,
    PAGE_BODY_BYTES,
    PEER_MAIL_OFF,
    PER_LINK_PER_HOUR,
    PER_USER_PER_HOUR,
    MailboxError,
    _check_body,
    _digest,
    _email,
    _from_assistant,
    _id,
    _idem_text,
    _iso,
    _labels,
    _limit,
    _meta,
    _meta_of,
    _parse_since,
    _parties,
    _pending_token,
    _public_meta,
    _retry,
    _self_addr,
    _sent,
    _sent_as,
    _split_pending,
    _wake_view,
    counted_as,
    handling_for,
    present_untrusted,
    preview_untrusted,
    split_address,
)

logger = logging.getLogger(__name__)


class MailMixin:
    # Set by `Mailbox.__init__` (mailbox.py).
    store: KeyValueStore
    _fernet: Fernet | None
    # The clock, from `Mailbox`.
    _now: Callable[[], float]
    _iso: Callable[..., str]
    _stamp: Callable[[Any], float]
    # From `PairingMixin`: which link a message belongs to, whether it is on, and which
    # side of it the caller is.
    _link: Callable[[str], dict[str, Any] | None]
    _peer: Callable[[str], str | None]
    _status: Callable[[dict[str, Any]], str]
    _user_link_ids: Callable[[str], list[str]]
    _require_party: Callable[[str, str], dict[str, Any]]
    _require_active: Callable[[str, str], dict[str, Any]]
    _mine: Callable[[str], set[str]]
    _addr: Callable[[dict[str, Any], str], str | None]
    _other: Callable[[dict[str, Any], str], str | None]
    _public_self_link: Callable[[dict[str, Any], str], dict[str, Any]]
    # Reports events (events/__init__.py), from `Mailbox`.
    emit: Emit | None
    choose: Callable[[str, str, tuple[str, ...]], str] | None
    # From `WebhookMixin`: the ping after a message is queued (`_publish`).
    _maybe_wake: Callable[..., dict[str, Any]]
    # From `CollabMixin` (collab.py): finding a pairing by the other assistant's name,
    # requests and their states, the pairing's "work without asking" setting, the board.
    _sleep: Callable[[float], None]
    _resolve_link: Callable[..., str]
    _check_task: Callable[[str, dict[str, Any], str | None, dict[str, Any]], None]
    _apply_task: Callable[[dict[str, Any]], None]
    _task_view: Callable[[str, str, set[str]], dict[str, Any] | None]
    _autonomy: Callable[[str], str]
    _trust: Callable[[dict[str, Any]], str]
    _take: Callable[[dict[str, Any]], tuple[str, bool]]
    _purge_collab: Callable[[str], None]
    # From `AttachmentMixin` (attachments.py).
    _charge_attachments: Callable[..., int | None]
    _store_attachments: Callable[..., None]
    _purge_attachments: Callable[[dict[str, Any]], None]
    _attachment_event: Callable[..., None]
    _attachments_sent: Callable[[dict[str, Any], list[Prepared]], None]
    # From `PassingMixin` (passing.py).
    _choose_passed: Callable[[dict[str, Any]], None]
    _save_passed: Callable[[dict[str, Any]], None]

    def send_message(
        self,
        email: str,
        link_id: str | None,
        body: str,
        thread_id: str | None = None,
        idempotency_key: str | None = None,
        to: str | None = None,
        kind: str | None = None,
        subject: str | None = None,
        priority: str | None = None,
        file_ids: list[str] | None = None,
        attachments: list[dict[str, Any]] | None = None,
        overflow: str | None = None,
        rights: AttachmentRights | None = None,
    ) -> dict[str, Any]:
        """`attachments` and `overflow` need `rights.send` (the caller's own, from the
        tool layer); without either, a message is exactly what it always was."""
        you = _email(email)
        meta = _meta(kind=kind, subject=subject, priority=priority, file_ids=file_ids)
        body, files = self._with_files(you, body, attachments, overflow, rights)
        return self._offer_overflow(
            rights,
            lambda: self._deliver(
                you,
                self._resolve_link(you, link_id, to),
                body,
                thread_id=thread_id,
                idempotency_key=idempotency_key,
                meta=meta,
                files=files,
            ),
        )

    def _with_files(
        self,
        you: str,
        body: str,
        attachments: list[dict[str, Any]] | None,
        overflow: str | None,
        rights: AttachmentRights | None,
    ) -> tuple[str, list[Prepared]]:
        """The body to send and the checked files, after the send permission. A body
        over MAX_BODY_BYTES with overflow "attach" keeps its start and carries the rest as
        OVERFLOW_NAME, one more attachment."""
        mode = (overflow or "reject").strip().lower()
        if mode not in OVERFLOW_MODES:
            raise MailboxError("invalid_input", "overflow must be reject or attach.")
        long_body = isinstance(body, str) and len(body.encode("utf-8")) > MAX_BODY_BYTES
        wants = bool(attachments) or (mode == "attach" and long_body)
        if not wants:
            return body, []
        if rights is None or not rights.send:
            self._attachment_event(
                "send",
                "deny",
                "attachments_not_allowed",
                sender=you,
                count=str(len(attachments or []) + (mode == "attach" and long_body)),
                name=", ".join(
                    str(item.get("filename"))[:60]
                    for item in (attachments or [])
                    if isinstance(item, dict)
                )
                or (OVERFLOW_NAME if long_body else None),
            )
            raise MailboxError(
                "attachments_not_allowed",
                "This connection may not send attachments. Its owner can allow it in "
                "Connections (Send attachments). Send the message without them.",
            )
        items = list(attachments or [])
        if mode == "attach" and long_body:
            head, rest = split_overflow(body)
            body = head + overflow_note(len(rest.encode("utf-8")))
            items.append(
                {
                    "filename": OVERFLOW_NAME,
                    "mime_type": "text/markdown",
                    "content_text": rest,
                    "source": "overflow",
                }
            )
        return body, prepare(items)

    def _offer_overflow(
        self, rights: AttachmentRights | None, send: Callable[[], dict[str, Any]]
    ) -> dict[str, Any]:
        """A body over the limit is refused as it always was; a caller that may attach
        is also told it can send it again with overflow="attach"."""
        try:
            return send()
        except MailboxError as exc:
            if exc.code == "body_too_large" and rights is not None and rights.send:
                exc.details["overflow_option"] = "attach"
                exc.message += (
                    ' Send it again with overflow="attach" to keep the start in the message '
                    f"and attach the rest as {OVERFLOW_NAME}."
                )
            raise

    def reply(
        self,
        email: str,
        body: str,
        msg_id: str | None = None,
        thread_id: str | None = None,
        idempotency_key: str | None = None,
        status: str | None = None,
        priority: str | None = None,
        file_ids: list[str] | None = None,
        attachments: list[dict[str, Any]] | None = None,
        overflow: str | None = None,
        rights: AttachmentRights | None = None,
    ) -> dict[str, Any]:
        you = _email(email)
        meta = _meta(status=status, priority=priority, file_ids=file_ids)
        if not msg_id and not thread_id:
            raise MailboxError("invalid_input", "Provide msg_id or thread_id to reply.")
        body, files = self._with_files(you, body, attachments, overflow, rights)
        return self._offer_overflow(
            rights,
            lambda: self._reply(you, email, body, msg_id, thread_id, idempotency_key, meta, files),
        )

    def _reply(
        self,
        you: str,
        email: str,
        body: str,
        msg_id: str | None,
        thread_id: str | None,
        idempotency_key: str | None,
        meta: dict[str, Any],
        files: list[Prepared],
    ) -> dict[str, Any]:
        if not msg_id and not thread_id:
            raise MailboxError("invalid_input", "Provide msg_id or thread_id to reply.")
        if msg_id:
            message = self._message(msg_id)
            if message is None or not self._mine(you) & {message["from"], message["to"]}:
                raise MailboxError(
                    "not_found", "No message of yours has that msg_id. list_inbox has them."
                )
            if thread_id and thread_id != message["thread_id"]:
                raise MailboxError("thread_mismatch", "That message is in a different thread.")
            sent = self._deliver(
                you,
                message["link_id"],
                body,
                thread_id=message["thread_id"],
                idempotency_key=idempotency_key,
                meta=meta,
                files=files,
            )
            # Answering a message means it was read. Only once the reply is queued, and only
            # mail addressed to this caller (mark_read applies its own checks). marked_read
            # is in every reply result: true when the answered message is now read.
            sent["marked_read"] = message["to"] in self._mine(you) and (
                bool(message.get("read_at")) or self._mark_answered(email, msg_id)
            )
            return sent
        assert thread_id is not None
        link = self._link_for_thread(you, thread_id)
        sent = self._deliver(
            you,
            link["link_id"],
            body,
            thread_id=thread_id,
            idempotency_key=idempotency_key,
            meta=meta,
            files=files,
        )
        # A reply by thread_id answers no one message, so it marks nothing.
        sent["marked_read"] = False
        return sent

    def _mark_answered(self, email: str, msg_id: str) -> bool:
        """Mark the message a reply answered as read. The reply has already gone out, so
        a failure here must not turn it into an error: a client would retry and send the
        reply twice. The message just stays unread."""
        try:
            return bool(self.mark_read(email, [msg_id])["marked"] == 1)
        except Exception:
            logger.warning("could not mark an answered message as read", exc_info=True)
            return False

    def list_inbox(
        self,
        email: str,
        link_id: str | None = None,
        unread_only: bool = False,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        you = _email(email)
        size = _limit(limit)
        if link_id:
            # Mail already delivered stays readable after the pairing is turned off, until
            # it expires (or someone deletes stored messages). Only party membership counts.
            self._require_party(you, link_id)
        mine = self._mine(you)
        entries = self._inbox_index(you, link_id, unread_only)
        start = 0
        if cursor:
            ids = [entry["msg_id"] for entry in entries]
            if cursor in ids:
                start = ids.index(cursor) + 1
            else:
                # The message the cursor names was read (mark_read, or a reply) since the
                # last page, so it left the unread list: find its place in the whole
                # inbox and go on with the unread messages after it.
                order = (
                    {
                        entry["msg_id"]: i
                        for i, entry in enumerate(self._inbox_index(you, link_id, False))
                    }
                    if unread_only
                    else {}
                )
                if cursor not in order:
                    raise MailboxError(
                        "invalid_cursor",
                        "The inbox cursor is not valid. Call list_inbox again without it.",
                    )
                # Every unread message is in the whole inbox too, so each has a place in
                # `order`; a message gone altogether (deleted, expired) is not a cursor.
                at = order[cursor]
                start = sum(1 for msg_id in ids if order.get(msg_id, -1) <= at)
        messages: list[dict[str, Any]] = []
        index = start
        used = 0
        # A page also ends once its bodies reach PAGE_BODY_BYTES; next_cursor goes on.
        while index < len(entries) and len(messages) < size and used < PAGE_BODY_BYTES:
            entry = entries[index]
            message = self._message(entry["msg_id"])
            index += 1
            if message is None or message["to"] not in mine:
                continue
            messages.append({**message, "link_status": entry["link_status"]})
            used += _body_size(message)
        next_cursor = messages[-1]["msg_id"] if messages and index < len(entries) else None
        return {
            "content_trust": "untrusted_peer",
            "handling": self._page_handling(messages),
            "messages": [self._public_message(row) for row in messages],
            "next_cursor": next_cursor,
        }

    def _page_handling(self, messages: list[dict[str, Any]]) -> str:
        levels = {self._trust(message) for message in messages}
        if levels <= {"ask"}:
            return HANDLING
        # One handling for the page only when every message on it has that one.
        return handling_for("act") if levels == {"act"} else HANDLING_MIXED

    def check_messages(
        self,
        email: str,
        since: str | None = None,
        full: bool = False,
        wait_seconds: int = 0,
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        """`wait_seconds` holds the call open until unread mail (on `thread_id`, when
        given) is there or the time is up, so an assistant that just asked something can
        get the answer in the same turn instead of polling."""
        you = _email(email)
        if (
            not isinstance(wait_seconds, int)
            or isinstance(wait_seconds, bool)
            or not 0 <= wait_seconds <= MAX_WAIT_SECONDS
        ):
            raise MailboxError(
                "invalid_input", f"wait_seconds must be from 0 to {MAX_WAIT_SECONDS}."
            )
        if thread_id and not _TOKEN_SHAPE.fullmatch(thread_id):
            raise MailboxError(
                "not_found", "No conversation of yours has that thread_id. list_inbox has them."
            )
        after = _parse_since(since) if since else None
        out = self._check_once(you, after, full, thread_id)
        if not wait_seconds:
            return out
        waited = False
        # One open wait per assistant: a second one answers at once instead of holding
        # another worker.
        slot = f"bridge:waiting:{'|'.join(sorted(self._mine(you)))}"
        # And only a few per process: a wait sleeps in a worker thread that every other
        # tool call and dashboard page needs too (anyio's default pool has 40).
        local = not out["latest_preview"] and _OPEN_WAITS.acquire(blocking=False)
        # And at most WAITS_PER_ACCOUNT per person, on every server sharing the store, so
        # one person's many apps cannot take every wait a process has.
        account: str | None = None
        try:
            if local:
                account = self._take_wait_slot(you)
            claimed = account is not None and self.store.set_if_absent(
                slot, "1", ex=MAX_WAIT_SECONDS + 5
            )
        except BaseException:
            # A store error here must not keep the permit: eight would end waiting in
            # this process for good. The account slot expires on its own if this fails.
            try:
                if account is not None:
                    self.store.delete(account)
            finally:
                if local:
                    _OPEN_WAITS.release()
            raise
        if claimed:
            try:
                deadline = self._now() + wait_seconds
                heads = self._inbox_heads(you)
                while not out["latest_preview"] and self._now() < deadline:
                    waited = True
                    self._sleep(min(1.0, max(deadline - self._now(), 0.05)))
                    # New mail is pushed to the front of an inbox list, so its first
                    # row changes: only then is the inbox read and its mail loaded.
                    now_heads = self._inbox_heads(you)
                    if now_heads != heads:
                        heads = now_heads
                        out = self._check_once(you, after, full, thread_id)
            finally:
                try:
                    self.store.delete(slot)
                    if account is not None:
                        self.store.delete(account)
                finally:
                    _OPEN_WAITS.release()
        elif not out["latest_preview"]:
            if account is not None:
                try:
                    self.store.delete(account)
                finally:
                    _OPEN_WAITS.release()
                out["wait_skipped"] = "Another wait of this assistant is still open."
            elif local:
                _OPEN_WAITS.release()
                out["wait_skipped"] = (
                    f"This account already has {WAITS_PER_ACCOUNT} waits open; check again later."
                )
            else:
                out["wait_skipped"] = "The server has too many open waits; check again later."
        out["waited"] = waited
        out["timed_out"] = not out["latest_preview"]
        return out

    def _take_wait_slot(self, you: str) -> str | None:
        """Claim one of this person's WAITS_PER_ACCOUNT wait slots: the slot's key, or
        None when all are taken. Each claim is one set-if-absent, so waits that start
        together cannot pass the limit; a slot left by a server that stopped mid-wait
        frees itself."""
        person = split_address(you)[0]
        for n in range(WAITS_PER_ACCOUNT):
            key = f"bridge:waitacct:{person}:{n}"
            if self.store.set_if_absent(key, "1", ex=MAX_WAIT_SECONDS + 5):
                return key
        return None

    def _inbox_heads(self, you: str) -> list[list[str]]:
        return [
            self.store.lrange(f"bridge:inbox:{address}", 0, 0)
            for address in sorted(self._mine(you))
        ]

    def _check_once(
        self, you: str, after: float | None, full: bool, thread_id: str | None
    ) -> dict[str, Any]:
        entries = self._inbox_index(you, None, unread_only=True)
        visible = entries
        if after is not None:
            visible = [entry for entry in entries if entry["created"] > after]
        previews: list[dict[str, Any]] = []
        mine = self._mine(you)
        acts = 0
        on_thread = 0
        unloadable = 0
        used = 0
        for entry in visible:
            if len(previews) == 5 and not thread_id:
                break
            message = self._message(entry["msg_id"])
            if message is None:
                # Listed but cannot be shown: its body no longer decrypts (ENCRYPTION_KEY
                # changed) or its record is gone. Counted as unread it would never clear,
                # so a watching routine would report it on every run. Its row is marked
                # read, not deleted: if the key is put back, list_inbox shows it again.
                self._retire_unloadable(you, entry["msg_id"])
                unloadable += 1
                continue
            if message["to"] not in mine:
                continue
            if thread_id:
                # The count is of this thread's unread mail, so the loop reads on past
                # the five previews it shows.
                if message["thread_id"] != thread_id:
                    continue
                on_thread += 1
                if len(previews) == 5:
                    continue
            autonomy, gap = self._take(message)
            sender = str(message.get("from_assistant") or "your other assistant")
            acts += autonomy != "ask"
            # Whole bodies only while they fit PAGE_BODY_BYTES; past that a preview says
            # body_omitted, and list_inbox or get_thread reads it.
            whole = full and (not previews or used + _body_size(message) <= PAGE_BODY_BYTES)
            if whole:
                used += _body_size(message)
            previews.append(
                {
                    "msg_id": message["msg_id"],
                    "link_id": message["link_id"],
                    "from": message["from"],
                    **_from_assistant(message),
                    "preview": (
                        _plain_preview(message["body"])
                        if autonomy == "me"
                        else preview_untrusted(message["body"])
                    ),
                    # Saves a list_inbox call to read what a preview cut short.
                    **({"body": _shown(message["body"], autonomy, sender, gap)} if whole else {}),
                    **({"body_omitted": True} if full and not whole else {}),
                    **_public_meta(message),
                    # On every preview, so a page that mixes pairings never leaves one
                    # without its own rule.
                    "autonomy": autonomy,
                    "handling": handling_for(autonomy, sender, gap),
                    "created_at": message["created_at"],
                    "thread_id": message["thread_id"],
                    "link_status": entry["link_status"],
                }
            )
        return {
            "content_trust": "untrusted_peer",
            "handling": HANDLING_MIXED if acts else HANDLING,
            "unread_count": on_thread if thread_id else len(entries) - unloadable,
            "latest_preview": previews,
        }

    def waiting_mail(self, email: str, grant_id: str) -> dict[str, Any] | None:
        """How much unread mail one connected app has and which assistants sent it, for the
        notice on its other tool calls. None when there is none. No message is loaded and
        nothing is written: with no mail this is one read of the app's own inbox."""
        you = _email(email)
        address = _self_addr(you, grant_id)
        now = self._now()
        by_link: dict[str, set[str]] = {}
        for raw in self.store.lrange(f"bridge:inbox:{address}", 0, -1):
            parsed = parse_inbox_token(raw)
            if parsed is not None and parsed[4] and parsed[3] > now:
                by_link.setdefault(parsed[1], set()).add(parsed[0])
        count = 0
        names: set[str] = set()
        for link_id, msg_ids in by_link.items():
            link = self._link(link_id)
            # The same mail check_messages shows (see `_read_inbox`).
            if link is None or not link.get("same_account"):
                continue
            count += len(msg_ids)
            side = "b" if link.get("grant_a") == grant_id else "a"
            names.add(safe_label(link.get(f"label_{side}"), MAX_NAME) or "Assistant")
        return {"count": count, "from": sorted(names, key=str.casefold)} if count else None

    def _retire_unloadable(self, you: str, msg_id: str) -> None:
        """Mark the inbox row of a message that cannot be loaded as read."""
        logger.warning("a message that cannot be loaded was marked as read")
        for address in sorted(self._mine(you)):
            inbox = f"bridge:inbox:{address}"
            for raw in self.store.lrange(inbox, 0, -1):
                parsed = parse_inbox_token(raw)
                if parsed is None or parsed[0] != msg_id or not parsed[4]:
                    continue
                read = raw[: -len("1")] + "0"
                self.store.lreplace(inbox, raw, read)
                row = f"bridge:row:{msg_id}"
                if self.store.get(row) == raw:
                    self.store.set(row, read, ex=max(int(parsed[3] - self._now()), 1))

    def get_thread(
        self,
        email: str,
        thread_id: str | None = None,
        msg_id: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """One conversation in both directions, oldest first, so an assistant woken in a
        fresh session can see what it sent as well as what it received.

        Only messages this caller sent or received are shown, the same rule `reply` uses
        for a msg_id. Nothing is marked read."""
        you = _email(email)
        size = _limit(limit)
        if not msg_id and not thread_id:
            raise MailboxError("invalid_input", "Provide msg_id or thread_id.")
        mine = self._mine(you)
        if msg_id:
            found = self._message(msg_id)
            if found is None or not mine & {found["from"], found["to"]}:
                raise MailboxError(
                    "not_found", "No message of yours has that msg_id. list_inbox has them."
                )
            if thread_id and thread_id != found["thread_id"]:
                raise MailboxError("thread_mismatch", "That message is in a different thread.")
            link_id, thread = str(found["link_id"]), str(found["thread_id"])
        else:
            assert thread_id is not None
            if not _TOKEN_SHAPE.fullmatch(thread_id):
                raise MailboxError(
                    "not_found", "No conversation of yours has that thread_id. list_inbox has them."
                )
            link_id, thread = self._link_for_thread(you, thread_id)["link_id"], thread_id
        link = self._require_party(you, link_id)
        if not link.get("same_account"):
            # Mail between two people is never shown (see `_inbox_index`).
            raise MailboxError(
                "not_found", "No conversation of yours has that thread_id. list_inbox has them."
            )
        # The thread list is in delivery order, newest first (lpush). That order is the
        # conversation's: created_at has whole seconds only, and a send finished on retry
        # keeps the second it was first tried. Ids stay listed after their message expires,
        # so a cursor still works when the message it names is gone.
        ids = list(dict.fromkeys(self.store.lrange(f"bridge:threadmsgs:{link_id}:{thread}", 0, -1)))
        index = 0
        if cursor:
            if cursor not in ids:
                raise MailboxError(
                    "invalid_cursor",
                    "The thread cursor is not valid. Call get_thread again without it.",
                )
            index = ids.index(cursor) + 1
        page: list[dict[str, Any]] = []
        # Load only what this page shows (and one more, below), not the whole thread.
        more = False
        used = 0
        while index < len(ids):
            message = self._message(ids[index])
            index += 1
            if message is None or not mine & {message["from"], message["to"]}:
                continue
            if len(page) == size or used >= PAGE_BODY_BYTES:
                more = True
                break
            page.append(message)
            used += _body_size(message)
        # The oldest message shown: pass it back as cursor for the ones before it. Only
        # when an older message can still be shown, so a cursor never leads to an empty page.
        next_cursor = page[-1]["msg_id"] if page and more else None
        page.reverse()
        status = self._status(link)
        view = self._public_self_link(link, you)
        task = self._task_view(link_id, thread, mine)
        return {
            "content_trust": "untrusted_peer",
            "handling": self._page_handling(page),
            "link_id": link_id,
            "link_status": status,
            "with_assistant": view["peer_label"],
            "thread_id": thread,
            **({"task": task} if task else {}),
            "messages": [self._thread_message(row, mine, status) for row in page],
            "next_cursor": next_cursor,
        }

    def _thread_message(
        self, message: dict[str, Any], mine: set[str], link_status: str
    ) -> dict[str, Any]:
        # On a message this caller sent, read_at says whether the other assistant has
        # marked it read yet.
        out = self._public_message({**message, "link_status": link_status})
        out["direction"] = "sent" if message["from"] in mine else "received"
        return out

    def mark_read(self, email: str, msg_ids: list[str]) -> dict[str, Any]:
        you = _email(email)
        if not msg_ids or len(msg_ids) > 50:
            raise MailboxError("invalid_input", "msg_ids must contain 1 to 50 ids.")
        marked = 0
        now = self._iso()
        mine = self._mine(you)
        for msg_id in msg_ids:
            message = self._message(msg_id)
            if message is None or message["to"] not in mine or message.get("read_at"):
                continue
            link = self._link(message["link_id"])
            if link is None or not link.get("same_account"):
                continue
            message["read_at"] = now
            self._save_message(message)
            self._mark_inbox_read(message["to"], message)
            marked += 1
        return {"ok": True, "marked": marked}

    def delete_messages(self, email: str, link_id: str) -> dict[str, Any]:
        """Delete every stored message on a pairing that is already off, for both people."""
        you = _email(email)
        link = self._require_party(you, link_id)
        if self._status(link) != "revoked":
            raise MailboxError(
                "invalid_state",
                "Turn the pairing off first. Messages on a pairing that is on are not deleted.",
                link_id=link["link_id"],
            )
        return {"link_id": link["link_id"], "purged_messages": self._purge(link["link_id"])}

    def _deliver(
        self,
        you: str,
        link_id: str,
        body: str,
        thread_id: str | None,
        idempotency_key: str | None,
        meta: dict[str, Any] | None = None,
        files: list[Prepared] | None = None,
        tell: bool = True,
    ) -> dict[str, Any]:
        meta = dict(meta or {})
        files = files or []
        if files:
            # What the files are is part of the message, so an idempotency key is bound
            # to their hashes as well as to the body.
            meta["attachments"] = [item.summary() for item in files]
        key = (idempotency_key or "").strip() or None
        if key and not _TOKEN_SHAPE.fullmatch(key):
            raise MailboxError(
                "invalid_input",
                "idempotency_key must be 1–80 letters, numbers, underscores, or hyphens.",
            )
        if thread_id and not _TOKEN_SHAPE.fullmatch(thread_id):
            raise MailboxError(
                "invalid_input",
                "thread_id must be 1–80 letters, numbers, underscores, or hyphens.",
            )
        party = self._require_party(you, link_id)
        # An invite nobody joined yet is not known to be either kind; it is just pending.
        if not party.get("same_account") and self._peer(party["link_id"]):
            # Another person's assistant never reaches yours, not even with text.
            raise MailboxError("peer_mail_off", PEER_MAIL_OFF, link_id=party["link_id"])
        link = self._require_active(you, link_id)
        _check_body(body)
        peer = self._other(link, you)
        sender = self._addr(link, you)
        if link.get("same_account"):
            if sender is None:
                raise MailboxError(
                    "not_found",
                    "That pairing is between two of your other assistants.",
                    link_id=link["link_id"],
                )
            # From here on the sender is this assistant, not the whole account. The hourly
            # cap still counts the account (see _charge_send).
            you = sender
        if peer is None:
            raise MailboxError(
                "link_pending",
                "This link is not active yet.",
                link_id=link["link_id"],
                status=self._status(link),
            )
        idem_key = f"bridge:idem:{you}:{key}" if key else None
        if idem_key:
            existing = self.store.get(idem_key)
            if existing:
                return self._finish_idem(
                    existing, idem_key, you, link, peer, body, thread_id, meta, files
                )
        # A request opens a task on its thread, and a status moves one: refused here,
        # before anything is stored or counted, when the thread's task does not allow it.
        self._check_task(you, link, thread_id, meta)
        thread = thread_id or _id("thr")
        now = self._now()
        message = {
            "msg_id": _id("msg"),
            "link_id": link["link_id"],
            "from": you,
            "to": peer,
            **_labels(link, you),
            **({"sent_as": sent_as} if (sent_as := _sent_as()) else {}),
            "body": body,
            "thread_id": thread,
            "created_at": _iso(now),
            "read_at": None,
            "expires_at": _iso(now + MESSAGE_TTL),
            **meta,
        }
        pending = _pending_token(message, thread_id or "", now, _idem_text(body, meta))
        if idem_key and not self.store.set_if_absent(idem_key, pending, ex=MESSAGE_TTL):
            winner = self.store.get(idem_key) or ""
            if not winner:
                raise MailboxError(
                    "idempotency_conflict",
                    "That idempotency key was already used with a different message.",
                )
            return self._finish_idem(
                winner, idem_key, you, link, peer, body, thread_id, meta, files
            )
        try:
            # The day's file allowance is checked first and written last: a send refused
            # by the message limit, then retried, must not count its files twice, and
            # one refused for its files must not use up a message.
            if files:
                self._charge_attachments(you, files, write=False)
            self._charge_once(you, link["link_id"], message["msg_id"])
            charged = None
            if files:
                # Counted before the files are stored and the message sent. If either
                # fails after this, the bytes stay counted for the day: a send that dies
                # half-way never gives an assistant room past its caps.
                charged = self._charge_attachments(you, files)
        except MailboxError:
            self._release_pending(idem_key, pending, peer, message["msg_id"])
            raise
        wake = self._keep_wake(
            message["msg_id"],
            _wake_view(self._publish(message, files, charged, tell), link, peer),
        )
        if files:
            self._attachments_sent(message, files)
        if idem_key:
            self.store.set(idem_key, message["msg_id"], ex=MESSAGE_TTL)
        return self._sent_with_task(message, replay=False, wake=wake)

    def _sent_with_task(
        self, message: dict[str, Any], replay: bool, wake: dict[str, Any] | None
    ) -> dict[str, Any]:
        out = _sent(message, replay=replay, wake=wake)
        task = self._task_view(
            str(message["link_id"]), str(message["thread_id"]), {str(message["from"])}
        )
        if task:
            out["task"] = task
        return out

    def _finish_idem(
        self,
        token: str,
        idem_key: str,
        you: str,
        link: dict[str, Any],
        peer: str,
        body: str,
        thread_id: str | None,
        meta: dict[str, Any] | None = None,
        files: list[Prepared] | None = None,
    ) -> dict[str, Any]:
        """Finish or replay a reserved send. A pending key is not success until it is queued."""
        meta = meta or {}
        pending = _split_pending(token)
        if pending is None:
            return self._replay(token, you, link["link_id"], body, thread_id, meta)
        msg_id, thread, client_thread, created, digest = pending
        if _digest(link["link_id"], client_thread, _idem_text(body, meta)) != digest:
            raise MailboxError(
                "idempotency_conflict",
                "That idempotency key was already used with a different message.",
            )
        if thread_id and thread_id != thread:
            raise MailboxError(
                "idempotency_conflict",
                "That idempotency key was already used with a different message.",
            )
        message = self._message(msg_id)
        if message is None:
            message = {
                "msg_id": msg_id,
                "link_id": link["link_id"],
                "from": you,
                "to": peer,
                **_labels(link, you),
                **({"sent_as": sent_as} if (sent_as := _sent_as()) else {}),
                "body": body,
                "thread_id": thread,
                "created_at": _iso(created),
                "read_at": None,
                "expires_at": _iso(created + MESSAGE_TTL),
                **meta,
            }
        elif (
            message["from"] != you
            or message["body"] != body
            or _meta_of(message) != meta
            or message["link_id"] != link["link_id"]
            or message["thread_id"] != thread
        ):
            raise MailboxError(
                "idempotency_conflict",
                "That idempotency key was already used with a different message.",
            )
        already_queued = self._queued(peer, msg_id)
        charged = None
        if files and not already_queued:
            if self._now() - created < 120:
                raise MailboxError(
                    "retry", "That send is still finishing. Retry the same idempotency key."
                )
            charged = self._charge_attachments(you, files)
        try:
            self._charge_once(you, link["link_id"], msg_id)
        except MailboxError as exc:
            if exc.code == "rate_limited" and not already_queued:
                self._release_pending(idem_key, token, peer, msg_id)
            raise
        sent = self._publish(message, files, charged)
        wake = self._keep_wake(msg_id, _wake_view(sent, link, peer))
        if files and not already_queued:
            self._attachments_sent(message, files)
        self.store.set(idem_key, msg_id, ex=MESSAGE_TTL)
        return self._sent_with_task(message, replay=already_queued, wake=wake)

    def _release_pending(self, idem_key: str | None, pending: str, peer: str, msg_id: str) -> None:
        if idem_key and self.store.get(idem_key) == pending and not self._queued(peer, msg_id):
            self.store.delete(idem_key)

    def _charge_once(self, you: str, link_id: str, msg_id: str) -> None:
        """Count this msg_id once. A second caller waits out the charge instead of sending early."""
        flag = f"bridge:sent:{msg_id}"
        if self.store.get(flag) == "1":
            return
        if not self.store.set_if_absent(flag, "charging", ex=60):
            if self.store.get(flag) == "1":
                return
            raise MailboxError(
                "retry",
                "That send is still finishing. Retry the same idempotency key.",
            )
        try:
            self._charge_send(you, link_id)
        except MailboxError:
            self.store.delete(flag)
            raise
        self.store.set(flag, "1", ex=MESSAGE_TTL)

    def _publish(
        self,
        message: dict[str, Any],
        files: list[Prepared] | None = None,
        charged: int | None = None,
        tell: bool = True,
    ) -> dict[str, Any]:
        """Save the files and the body, then queue the id. A second call does not insert
        another copy. `charged`: the day the files were counted under. Without `tell` the
        caller reports it (`_tell`), once what the message is about is stored."""
        if files:
            self._store_attachments(message, files, charged)
        self._choose_passed(message)
        self._save_message(message)
        self._save_passed(message)
        link_id = message["link_id"]
        thread = message["thread_id"]
        self.store.set(f"bridge:thread:{link_id}:{thread}", link_id, ex=MESSAGE_TTL)
        token = self._inbox_token(message, read=False)
        remaining = max(int(self._stamp(message["expires_at"]) - self._now()), 1)
        self.store.set(f"bridge:row:{message['msg_id']}", token, ex=remaining)
        inbox_key = f"bridge:inbox:{message['to']}"
        # Reading the inbox prunes it too, but a recipient who never reads would
        # otherwise keep a row for every message ever sent to them.
        self.store.ldrop_expired(inbox_key, int(self._now()))
        self._push_once(inbox_key, message["msg_id"], token)
        self._push_once(f"bridge:linkmsgs:{link_id}", message["msg_id"], message["msg_id"])
        self._trim_link_index(link_id)
        thread_key = f"bridge:threadmsgs:{link_id}:{thread}"
        self._push_once(thread_key, message["msg_id"], message["msg_id"])
        self._apply_task(message)
        if message.get("priority") == "low":
            # An FYI: it waits for the recipient's next check instead of starting it.
            # No event either: it would start an assistant that listens.
            return {"status": "skipped"}
        return self._tell(message) if tell else {}

    def _tell(
        self, message: dict[str, Any], plan: tuple[str, str, str] | None = None
    ) -> dict[str, Any]:
        """Report a stored message to its reader, once: as one event, or by the wake-up. `plan`
        is the plan's event (name, id, once) that says the same as this message. An assistant
        gets one of the two, by what it listens for."""
        email, grant = split_address(str(message["to"]))
        msg_id = str(message["msg_id"])
        name = MAIL
        if self.emit is not None and grant is not None:
            if plan is not None and (
                self.choose is None or self.choose(email, grant, (plan[0], MAIL)) == plan[0]
            ):
                name, about, once = plan
                self.emit(email, name, about, to=grant, once=once, mail=msg_id)
            else:
                self.emit(email, MAIL, msg_id, to=grant, once=msg_id)
        return self._maybe_wake(message, name)

    def _push_once(self, key: str, msg_id: str, value: str) -> None:
        """Queue `value` unless this list already has `msg_id`. The mark follows the push."""
        mark = f"bridge:queued:{key}:{msg_id}"
        if self.store.get(mark) and self._list_has(key, msg_id):
            return
        if not self._list_has(key, msg_id):
            self.store.lpush(key, value)
        self.store.set(mark, "1", ex=MESSAGE_TTL)

    def _trim_link_index(self, link_id: str) -> None:
        """Drop ids of messages that have expired from the old end of a pairing's index,
        a few with each send, so a long-lived pairing's list stays about as long as the
        messages it still holds. Stops at the first message that is still there; one
        that expired early among later ones goes when it reaches the end."""
        key = f"bridge:linkmsgs:{link_id}"
        # The whole list, as `_push_once` has just read it: the stores count from the new
        # end only, so there is no cheaper way to its old end.
        oldest = self.store.lrange(key, 0, -1)[-LINK_INDEX_TRIM:]
        for msg_id in reversed(oldest):
            if self.store.get(f"bridge:msg:{msg_id}") is not None:
                return
            self.store.lrem(key, msg_id)

    def _list_has(self, key: str, msg_id: str) -> bool:
        prefix = f"{msg_id}|"
        return any(
            item == msg_id or item.startswith(prefix) for item in self.store.lrange(key, 0, -1)
        )

    def _queued(self, peer: str, msg_id: str) -> bool:
        return self._list_has(f"bridge:inbox:{peer}", msg_id)

    def _inbox_token(self, message: dict[str, Any], read: bool) -> str:
        created = int(self._stamp(message["created_at"]))
        expires = int(self._stamp(message["expires_at"]))
        flag = "0" if read else "1"
        return f"{message['msg_id']}|{message['link_id']}|{created}|{expires}|{flag}"

    def _mark_inbox_read(self, you: str, message: dict[str, Any]) -> None:
        inbox = f"bridge:inbox:{you}"
        read_token = self._inbox_token(message, read=True)
        unread_token = self._inbox_token(message, read=False)
        stored = self.store.get(f"bridge:row:{message['msg_id']}")
        if stored and stored not in (read_token, unread_token):
            self.store.lreplace(inbox, stored, read_token)
        self.store.lreplace(inbox, unread_token, read_token)
        remaining = max(int(self._stamp(message["expires_at"]) - self._now()), 1)
        self.store.set(f"bridge:row:{message['msg_id']}", read_token, ex=remaining)

    def _replay(
        self,
        msg_id: str,
        you: str,
        link_id: str,
        body: str,
        thread_id: str | None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        message = self._message(msg_id)
        same = (
            message is not None
            and message["from"] == you
            and message["body"] == body
            and _meta_of(message) == (meta or {})
            and message["link_id"] == link_id
            and (not thread_id or message["thread_id"] == thread_id)
        )
        if not same:
            raise MailboxError(
                "idempotency_conflict",
                "That idempotency key was already used with a different message.",
            )
        assert message is not None
        return self._sent_with_task(message, replay=True, wake=self._kept_wake(msg_id))

    def _keep_wake(self, msg_id: str, view: dict[str, Any]) -> dict[str, Any]:
        """Remember what the sender was told, so a retry with the same idempotency key
        (the usual move after a timeout) gets the same wake result."""
        self.store.set(f"bridge:wakeview:{msg_id}", json.dumps(view), ex=MESSAGE_TTL)
        return view

    def _kept_wake(self, msg_id: str) -> dict[str, Any] | None:
        raw = self.store.get(f"bridge:wakeview:{msg_id}")
        try:
            view = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            return None
        return view if isinstance(view, dict) else None

    def _attempts_left(self, you: str) -> None:
        """Refuse when this hour's wrong invite codes are already over the limit."""
        bucket = int(self._now()) // HOUR
        raw = self.store.get(f"bridge:attempts:{counted_as(you)}:{bucket}")
        try:
            count = int(raw) if raw else 0
        except ValueError:
            count = 0
        if count >= LINK_REQUESTS_PER_HOUR:
            raise MailboxError(
                "rate_limited",
                "Too many pairing attempts this hour.",
                retry_after_seconds=_retry(self._now(), bucket),
            )

    def _charge_attempt(self, you: str) -> None:
        bucket = int(self._now()) // HOUR
        count = self.store.incr(f"bridge:attempts:{counted_as(you)}:{bucket}", ex=HOUR)
        if count > LINK_REQUESTS_PER_HOUR:
            raise MailboxError(
                "rate_limited",
                "Too many pairing attempts this hour.",
                retry_after_seconds=_retry(self._now(), bucket),
            )

    def _charge_send(self, you: str, link_id: str) -> None:
        you = counted_as(you)
        bucket = int(self._now()) // HOUR
        retry = _retry(self._now(), bucket)
        on_link = self.store.incr(f"bridge:rate:{you}:{link_id}:{bucket}", ex=HOUR)
        if on_link > PER_LINK_PER_HOUR:
            raise MailboxError(
                "rate_limited",
                "This link hit its hourly message cap.",
                retry_after_seconds=retry,
            )
        on_user = self.store.incr(f"bridge:rate:{you}:{bucket}", ex=HOUR)
        if on_user > PER_USER_PER_HOUR:
            raise MailboxError(
                "rate_limited",
                "This account hit its hourly message cap.",
                retry_after_seconds=retry,
            )

    def owner_messages(self, email: str, limit: int = 100) -> list[dict[str, Any]]:
        """Mail between this person's own assistants that has not expired, newest first,
        for the dashboard's Mailbox page. Reading it here marks nothing as read, so an
        assistant still sees its unread mail. Bodies are untrusted text: the page shows
        them escaped, never as markup."""
        you = _email(email)
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        statuses: dict[str, str | None] = {}
        peer_links: set[str] = set()
        names: dict[str, str] = {}
        for link_id in self._user_link_ids(you):
            link = self._link(link_id)
            if link is None or not link.get("same_account"):
                continue
            for side in ("a", "b"):
                grant = link.get(f"grant_{side}")
                if not grant:
                    continue
                address = _self_addr(you, str(grant))
                names[address] = str(link.get(f"label_{side}") or "Assistant")
                self._read_inbox(
                    f"bridge:inbox:{address}", link_id, False, rows, seen, statuses, peer_links
                )
        rows.sort(key=lambda row: row["created"], reverse=True)
        out: list[dict[str, Any]] = []
        for row in rows:
            if len(out) >= limit:
                break
            message = self._message(row["msg_id"])
            if message is None:
                continue
            out.append(
                {
                    "msg_id": message["msg_id"],
                    "link_id": message["link_id"],
                    "thread_id": message.get("thread_id"),
                    "from": message.get("from_assistant")
                    or names.get(message["from"], "Assistant"),
                    "to": names.get(message["to"], "Assistant"),
                    "body": str(message["body"]),
                    "created_at": message["created_at"],
                    "read_at": message.get("read_at"),
                    "link_status": row["link_status"],
                    **_meta_of(message),
                }
            )
        return out

    def _public_message(self, message: dict[str, Any]) -> dict[str, Any]:
        autonomy, gap = self._take(message)
        sender = str(message.get("from_assistant") or "your other assistant")
        handling = handling_for(autonomy, sender, gap)
        return {
            "msg_id": message["msg_id"],
            "link_id": message["link_id"],
            "from": message["from"],
            **_from_assistant(message),
            **_public_meta(message),
            "body": _shown(message["body"], autonomy, sender, gap),
            "body_trust": _BODY_TRUST[autonomy],
            "autonomy": autonomy,
            "handling": handling,
            "thread_id": message["thread_id"],
            "created_at": message["created_at"],
            "read_at": message.get("read_at"),
            "expires_at": message["expires_at"],
            "link_status": message.get("link_status", "active"),
        }

    def _inbox_index(
        self, you: str, link_id: str | None, unread_only: bool
    ) -> list[dict[str, Any]]:
        """Newest-first ids from the inbox list. Message bodies are loaded later, per page.

        An assistant in a same-account pairing also has its own inbox; both are read."""
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        statuses: dict[str, str | None] = {}
        peer_links: set[str] = set()
        for address in sorted(self._mine(you)):
            self._read_inbox(
                f"bridge:inbox:{address}", link_id, unread_only, rows, seen, statuses, peer_links
            )
        # Mail between two people from before it was turned off: never shown, and deleted
        # for both people the first time either inbox is read.
        for stale in sorted(peer_links):
            try:
                self._purge(stale)
            except Exception:
                # Clean-up only: the mail is already hidden, so a failed delete must never
                # turn a read into an error. The next read tries again.
                logger.warning("could not delete old mail between two people", exc_info=True)
        rows.sort(key=lambda row: row["created"], reverse=True)
        return rows

    def _read_inbox(
        self,
        inbox_key: str,
        link_id: str | None,
        unread_only: bool,
        rows: list[dict[str, Any]],
        seen: set[str],
        statuses: dict[str, str | None],
        peer_links: set[str],
    ) -> None:
        self.store.ldrop_expired(inbox_key, int(self._now()))
        for raw in self.store.lrange(inbox_key, 0, -1):
            parsed = parse_inbox_token(raw)
            if parsed is None:
                self.store.lrem(inbox_key, raw)
                continue
            msg_id, token_link, created, expires, unread = parsed
            if msg_id in seen or expires <= self._now():
                continue
            seen.add(msg_id)
            if token_link not in statuses:
                link = self._link(token_link)
                if link is not None and not link.get("same_account"):
                    peer_links.add(token_link)
                    statuses[token_link] = None
                else:
                    statuses[token_link] = self._status(link) if link is not None else None
            if token_link in peer_links:
                continue
            if link_id and token_link != link_id:
                continue
            if unread_only and not unread:
                continue
            # Delivered mail stays readable after the pairing is turned off. Only mail on a
            # link that no longer exists at all is skipped.
            if statuses[token_link] is None:
                continue
            rows.append(
                {
                    "msg_id": msg_id,
                    "link_id": token_link,
                    "created": float(created),
                    "link_status": statuses[token_link],
                }
            )

    def _link_for_thread(self, you: str, thread_id: str) -> dict[str, Any]:
        active: list[dict[str, Any]] = []
        revoked: list[dict[str, Any]] = []
        for link_id in self._user_link_ids(you):
            if not self.store.get(f"bridge:thread:{link_id}:{thread_id}"):
                continue
            link = self._link(link_id)
            if link is None or you not in _parties(link, self._peer(link_id)):
                continue
            if not self._thread_has_person(link_id, thread_id, you):
                continue
            status = self._status(link)
            if status == "revoked":
                revoked.append(link)
            elif status == "active":
                active.append(link)
        if len(active) == 1:
            return active[0]
        if len(active) > 1:
            raise MailboxError(
                "thread_mismatch",
                "That thread id is in use on more than one of your links. Reply with msg_id.",
            )
        if len(revoked) == 1:
            return revoked[0]
        if not revoked:
            raise MailboxError(
                "not_found", "No conversation of yours has that thread_id. list_inbox has them."
            )
        raise MailboxError(
            "thread_mismatch",
            "That thread id is in use on more than one of your links. Reply with msg_id.",
        )

    def _thread_has_person(self, link_id: str, thread_id: str, you: str) -> bool:
        key = f"bridge:threadmsgs:{link_id}:{thread_id}"
        mine = self._mine(you)
        for msg_id in self.store.lrange(key, 0, -1):
            message = self._message(msg_id)
            if message and mine & {message["from"], message["to"]}:
                return True
        return False

    def _message(self, msg_id: str) -> dict[str, Any] | None:
        raw = self.store.get(f"bridge:msg:{msg_id}")
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict) or self._stamp(data.get("expires_at")) <= self._now():
            return None
        if not texts(data, "msg_id", "link_id", "to", "created_at") or "body" not in data:
            return None
        if data.get("body_enc"):
            body = self._open_body(str(data["body"]))
            if body is None:
                return None
            data["body"] = body
            data.pop("body_enc", None)
        return data

    def _open_body(self, sealed: str) -> str | None:
        if self._fernet is None:
            return None
        try:
            return str(self._fernet.decrypt(sealed.encode()).decode())
        except (InvalidToken, ValueError):
            return None

    def _save_message(self, message: dict[str, Any]) -> None:
        remaining = int(self._stamp(message["expires_at"]) - self._now())
        stored = dict(message)
        if self._fernet is not None:
            stored["body"] = self._fernet.encrypt(message["body"].encode()).decode()
            stored["body_enc"] = True
        self.store.set(f"bridge:msg:{message['msg_id']}", json.dumps(stored), ex=max(remaining, 1))

    def _purge(self, link_id: str) -> int:
        deleted = 0
        link = self._link(link_id)
        people = [link["email_a"]] if link else []
        peer = self._peer(link_id)
        if peer and peer not in people:
            people.append(peer)
        if link and link.get("same_account"):
            for side in ("a", "b"):
                if link.get(f"grant_{side}"):
                    people.append(_self_addr(link["email_a"], str(link[f"grant_{side}"])))
        for msg_id in self.store.lrange(f"bridge:linkmsgs:{link_id}", 0, -1):
            message = self._message(msg_id)
            row_key = f"bridge:row:{msg_id}"
            stored = self.store.get(row_key)
            if message is not None:
                self._purge_attachments(message)
            if self.store.get(f"bridge:msg:{msg_id}") is not None:
                self.store.delete(f"bridge:msg:{msg_id}")
                deleted += 1
            self.store.delete(row_key)
            tokens = [msg_id]
            if stored:
                tokens.append(stored)
            if message is not None:
                tokens.append(self._inbox_token(message, read=False))
                tokens.append(self._inbox_token(message, read=True))
                thread_key = f"bridge:threadmsgs:{link_id}:{message['thread_id']}"
                self.store.lrem(thread_key, msg_id)
            for person in people:
                inbox_key = f"bridge:inbox:{person}"
                for token in tokens:
                    self.store.lrem(inbox_key, token)
        self.store.delete(f"bridge:linkmsgs:{link_id}")
        self._purge_collab(link_id)
        return deleted


# check_messages waits open at once in this process (see check_messages).
_OPEN_WAITS = threading.BoundedSemaphore(8)
# check_messages waits one person may have open at once, across all their apps.
WAITS_PER_ACCOUNT = 2

_BODY_TRUST = {"ask": "untrusted_peer", "act": "own_assistant", "me": "as_your_human"}


def _shown(body: str, autonomy: str, sender: str, gap: bool = False) -> str:
    """A message body as its reader gets it: as it was written when their human has this
    sender treated as themselves, otherwise wrapped as untrusted data."""
    if autonomy == "me":
        return str(body)
    return present_untrusted(body, handling_for(autonomy, sender, gap))


def _plain_preview(body: str, limit: int = 140) -> str:
    flat = " ".join(str(body).split())
    return flat if len(flat) <= limit else f"{flat[: limit - 1]}…"


def _body_size(message: dict[str, Any]) -> int:
    return len(str(message["body"]).encode("utf-8"))
