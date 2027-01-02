"""Telling an assistant's own web address that something happened.

An assistant asks for it (`events/subscribe`) and asks again before a day is over, or it
ends. What is sent is an event of `log.py`: ids and a time, signed with the secret the
assistant chose (Standard Webhooks). It goes to an address its human allows, through the
same checked connection as a wake-up (wake.py), after the address has shown that it wants it.

A subscription remembers the last event its address took. Sending is: read the log from
there, post, move on. A crash in between sends that event again and never skips it. Nothing
is sent when the assistant may no longer hear of the event: the subscription is ended.
"""

import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import secrets
import ssl
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import UTC, datetime
from typing import Any

from ..audit import app_tag, audit, audit_owner
from ..auth import Principal, current_principal
from ..errors import report_exception
from ..external import acting_as
from ..jsontext import json_object
from ..policy import closed_now
from ..store import KeyValueStore, previous_keys
from ..store.change import KeepsChangingError, change_field
from ..untrusted import MAX_NAME, safe_label
from ..wake import WakeSettings, approve_url, inspect_url, open_record, post_to, seal_for_target
from .due import MAIL
from .log import EVENTS, HEAD, EventLog, Place, may_receive

logger = logging.getLogger(__name__)

SUBS_KEY = "events:subs"
# Other fields of that hash, by connected app: the hosts its human lets it use, the one that
# waits for them, and the one it began to use by itself.
_HOSTS = "hosts|"
_ASK = "ask|"
_NOTE = "note|"

MAX_TTL = 24 * 3600
MIN_TTL = 60
MAX_PER_APP = 20
MAX_URL = 2000
ASK_TTL = 7 * 24 * 3600
NOTE_TTL = 14 * 24 * 3600
# After a human said no to a host, that assistant may not ask for it again for this long.
DENIED_FOR = 24 * 3600

# After each failure in a row, how long until the next try. One more failure and nothing is
# sent until the assistant subscribes again.
RETRY_AFTER = (60, 300, 900, 3600)
# Answers that mean "do not send this one again": gone, and too large.
_NOT_AGAIN = (410, 413)
# While the secret changes, both the old and the new one sign for this long.
BOTH_SECRETS_FOR = 600
# How long one server holds a subscription while it sends. Longer than any one send takes.
_HOLD = 30
# How long whatever caused an event waits for the webhooks it sends.
SEND_WAIT = 4.0
# The most events sent to one address in one go.
_AT_ONCE = 20
_SCHEME = "events"


class SubscribeError(Exception):
    """`why`: address, secret, unreachable, host, full or retry. `text` is for the
    assistant, and `reason` is one of the extension's words for a failed connection."""

    def __init__(self, why: str, text: str, reason: str = "") -> None:
        super().__init__(text)
        self.why = why
        self.text = text
        self.reason = reason


_WRONG_ADDRESS = (
    "delivery.url must be an https address with a host name that is on the public "
    "internet: port 443, no user, password, query or fragment, and not an IP address."
)
_HOST = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+")


def _host_of(url: str) -> str:
    """The host of an address that is written as one may be. Nothing is looked up. Raises
    SubscribeError."""
    try:
        if len(url) > MAX_URL or not url.isascii() or not url.isprintable() or " " in url:
            raise ValueError("not an address")
        host = inspect_url(url, None)[0]
        if not _HOST.fullmatch(host):
            raise ValueError("not a host name")
        return host
    except ValueError:
        raise SubscribeError("address", _WRONG_ADDRESS) from None


def subscription_id(email: str, grant: str, url: str, name: str, arguments: str) -> str:
    key = json.dumps([email, grant, url, name, arguments])
    return "sub_" + hashlib.sha256(key.encode()).hexdigest()[:32]


def secret_bytes(secret: str) -> bytes:
    """The key in a `whsec_` secret. Raises SubscribeError."""
    try:
        head, _, rest = secret.partition("whsec_")
        key = b"" if head else base64.b64decode(rest, validate=True)
    except (binascii.Error, ValueError):
        key = b""
    if not 24 <= len(key) <= 64:
        raise SubscribeError(
            "secret", "delivery.secret must be whsec_ and then 24 to 64 bytes in base64."
        )
    return key


def signature(keys: list[bytes], message_id: str, at: int, body: str) -> str:
    signed = f"{message_id}.{at}.{body}".encode()
    return " ".join(
        "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
        for key in keys
    )


def _what_failed(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, ssl.SSLError):
        return "tls_error"
    # An address that is no longer public says no more than one that does not answer.
    return "connection_refused"


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


class Webhooks:
    # It causes no event itself, so no poll runs it: only the tick (due.py).
    events: frozenset[str] = frozenset()

    def __init__(
        self,
        log: EventLog,
        encryption_key: str,
        wake: WakeSettings,
        *,
        principal_of: Callable[[str], Principal | None],
        offered: Callable[[str], bool],
        watch: Callable[[str], None],
        base_url: str = "",
    ) -> None:
        self.log = log
        self.wake = wake
        # What a connected app is and may do now, or None once it is gone.
        self.principal_of = principal_of
        # Whether this server has a tool.
        self.offered = offered
        self.watch = watch
        self.base_url = base_url
        self._keks = [
            hmac.new(key.strip().encode(), b"botrbac event secret v1", hashlib.sha256).digest()
            for key in (encryption_key, *previous_keys(encryption_key))
        ]
        # `bridge:woke:<msg_id>` (bridge/webhooks.py): one message wakes its reader once.
        # `claim_mark` takes it and answers what it said if it was taken,
        # `end_mark` says how it went.
        self.claim_mark: Callable[[str], str | None] = lambda _msg_id: None
        self.end_mark: Callable[[str, bool], None] = lambda _msg_id, _sent: None
        # Told whose account it is before anything of a webhook is stored, so their pages look.
        self.note_use: Callable[[str], None] = lambda _email: None
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="events")

    def _store(self, email: str) -> KeyValueStore:
        return self.log.store_for(email)

    def _now(self) -> float:
        return self.log.clock()

    # --- subscribing -----------------------------------------------------------------------

    def subscribe(
        self,
        principal: Principal,
        name: str,
        url: str,
        secret: str,
        *,
        arguments: str = "{}",
        place: Place | None = None,
        max_age: float | None = None,
        ttl: float | None = None,
    ) -> dict[str, Any]:
        """Start, or keep, telling `url` about one event. The caller has checked that this
        connected app may hear of it. Raises SubscribeError."""
        email, grant = str(principal.email), str(principal.grant_id)
        secret_bytes(secret)
        host = _host_of(url)
        store = self._store(email)
        rows = self._rows(email)
        sub_id = subscription_id(email, grant, url, name, arguments)
        live = self._live(rows)
        mine = [sub for sub in live.values() if sub["grant"] == grant]
        if sub_id not in live and len(mine) >= MAX_PER_APP:
            raise SubscribeError(
                "full", f"This assistant already has {MAX_PER_APP} subscriptions. End one first."
            )
        self.note_use(email)
        # Before the name is looked up: a lookup already tells whoever runs that name something,
        # and its answer would tell an assistant which names exist inside this network.
        self._host_rule(principal, email, grant, host, name)
        self._look_up(url)
        if not any(sub["url"] == url for sub in mine):
            self._challenge(sub_id, url, secret)
        tag = app_tag(grant)
        now = self._now()
        # Where a new one starts. For one that is live it is not used.
        batch = self.log.read(
            email,
            name,
            tag,
            place,
            max_age=max_age,
            limit=1,
            with_person=may_receive(principal, "handoff.offered"),
        )
        expires = now + min(max(MAX_TTL if ttl is None else ttl, MIN_TTL), MAX_TTL)
        sealed = seal_for_target(secret, self._keks[0], sub_id, _SCHEME, url)
        before: dict[str, Any] = {}

        def edit(raw: str | None) -> str:
            old = self._parse(raw)
            before.clear()
            if old is not None and old["expires"] > now:
                before.update(old)
                sub = {**old, "expires": expires, "secret": sealed}
                if self._secret(old, sub_id) != secret:
                    sub["old"] = {**old["secret"], "until": now + BOTH_SECRETS_FOR}
                if not old["active"]:
                    # Asking again is how an address that failed too often is tried again.
                    sub.update(active=True, fails=0, next=0)
            else:
                # Where it starts. An address asked again after it ended starts where its
                # assistant says it was.
                sub = {
                    "grant": grant,
                    "name": name,
                    "args": arguments,
                    "url": url,
                    "secret": sealed,
                    "made": now,
                    "expires": expires,
                    "last": batch.start,
                    "active": True,
                    "fails": 0,
                    "next": 0,
                }
            return json.dumps(sub)

        try:
            saved = self._parse(change_field(store, SUBS_KEY, sub_id, edit))
        except KeepsChangingError:
            raise SubscribeError(
                "retry", "The subscription kept changing. Try again in a moment."
            ) from None
        assert saved is not None
        self.log.note_address(email, tag, name, expires)
        self.watch(email)
        if not before:
            self._note(principal, "events_subscribe", "allow", "ok", name, host)
        place_now = Place(str(saved["last"]), now, now)
        out: dict[str, Any] = {
            "id": sub_id,
            "refreshBefore": _iso(expires),
            "cursor": self.log.cursor(email, tag, name, arguments, place_now),
            "truncated": batch.truncated and not before,
        }
        if before:
            out["deliveryStatus"] = _status(before)
        return out

    def _look_up(self, url: str) -> None:
        """Raises SubscribeError unless every address of the host is a public one."""
        try:
            approve_url(url, None, self.wake.lookup)
        except (ValueError, UnicodeError):
            raise SubscribeError("address", _WRONG_ADDRESS) from None
        except OSError:
            raise SubscribeError(
                "unreachable", "The host of delivery.url could not be found.", "connection_refused"
            ) from None

    def _challenge(self, sub_id: str, url: str, secret: str) -> None:
        """Ask the address whether it wants this. Raises SubscribeError when it does not say
        yes: otherwise an assistant could have this server knock at anyone's door."""
        nonce = secrets.token_urlsafe(32)
        body = json.dumps({"type": "verification", "challenge": nonce}, separators=(",", ":"))
        message_id = f"msg_verification_{secrets.token_urlsafe(18)}"
        reason = "challenge_failed"
        try:
            status, answer = self._post(sub_id, url, [secret_bytes(secret)], message_id, body)
            said = json_object(answer.decode()).get("challenge") if 200 <= status < 300 else None
            if isinstance(said, str) and hmac.compare_digest(said.encode(), nonce.encode()):
                return
        except (ValueError, UnicodeError):
            pass
        except OSError as exc:
            reason = _what_failed(exc)
        raise SubscribeError(
            "unreachable",
            "delivery.url did not answer the check. It must answer a POST of type "
            'verification with {"challenge": "<the same value>"} and a 2xx status.',
            reason,
        )

    def _post(
        self, sub_id: str, url: str, keys: list[bytes], message_id: str, body: str
    ) -> tuple[int, bytes]:
        at = int(self._now())
        headers = {
            "content-type": "application/json",
            "accept": "application/json",
            "user-agent": "botrbac-events/1",
            "webhook-id": message_id,
            "webhook-timestamp": str(at),
            "webhook-signature": signature(keys, message_id, at, body),
            "x-mcp-subscription-id": sub_id,
        }
        return post_to(self.wake, url, body, headers)

    # --- which hosts -----------------------------------------------------------------------

    def _host_rule(
        self, principal: Principal, email: str, grant: str, host: str, name: str
    ) -> None:
        """An assistant's events may go only where its human agreed. A host on the server's
        own list may be the first one without asking, and the Inbox says so. Any other host,
        and any second one, waits for the human. Raises SubscribeError while it does."""
        store = self._store(email)
        field = _HOSTS + grant
        now = self._now()
        known = _fields(store.hget(SUBS_KEY, field))
        if host in known.get("ok", []):
            return
        first: list[bool] = []

        def edit(raw: str | None) -> str | None:
            first.clear()
            hosts = _fields(raw)
            if hosts.get("ok") or host not in {h.lower() for h in self.wake.allowlist}:
                return None
            first.append(True)
            return json.dumps({**hosts, "ok": [host]})

        try:
            change_field(store, SUBS_KEY, field, edit)
        except KeepsChangingError:
            first.clear()
        label = safe_label(principal.client_name, MAX_NAME)
        row = {"host": host, "name": name, "at": now, "label": label}
        if first:
            store.hset(SUBS_KEY, _NOTE + grant, json.dumps(row))
            return
        self._note(principal, "events_subscribe", "deny", "events_host_waiting", name, host)
        if now - float(known.get("no", {}).get(host, 0)) < DENIED_FOR:
            raise SubscribeError(
                "host", "Your human said no to this address. Do not ask for it again today."
            )
        waiting = _fields(store.hget(SUBS_KEY, _ASK + grant))
        if waiting.get("host") != host or now - float(waiting.get("at", 0)) >= ASK_TTL:
            # One question per assistant. A newer one replaces it under a new id, so a yes is
            # only ever for the host the page showed.
            asked = {**row, "id": secrets.token_urlsafe(12)}
            store.hset(SUBS_KEY, _ASK + grant, json.dumps(asked))
        raise SubscribeError(
            "host",
            f"Your human must allow {host} first: {self.base_url}/activity?tab=mailbox#wake-asks . "
            "Show them this link, and subscribe again once they have.",
        )

    def host_asks(self, email: str) -> list[dict[str, Any]]:
        """Dashboard: the hosts that wait for this person, newest first."""
        now = self._now()
        rows = [
            {**_fields(raw), "grant": field.removeprefix(_ASK)}
            for field, raw in self._rows(email).items()
            if field.startswith(_ASK)
        ]
        live = [r for r in rows if r.get("id") and now - float(r.get("at", 0)) < ASK_TTL]
        live.sort(key=lambda row: float(row["at"]), reverse=True)
        return [
            {**r, "at": _iso(float(r["at"])), "until": _iso(float(r["at"]) + ASK_TTL)} for r in live
        ]

    def host_notes(self, email: str) -> list[dict[str, Any]]:
        """Dashboard: the hosts assistants began to use by themselves lately."""
        now = self._now()
        return [
            {**row, "grant": field.removeprefix(_NOTE), "at": _iso(float(row["at"]))}
            for field, raw in self._rows(email).items()
            if field.startswith(_NOTE)
            and (row := _fields(raw))
            and now - float(row.get("at", 0)) < NOTE_TTL
        ]

    def decide_host(self, email: str, grant: str, ask_id: str, approve: bool) -> bool:
        """Dashboard only: the person's answer to one waiting host. `ask_id` is the one the page
        showed. False when that question is gone or was replaced."""
        _only_a_person()
        store = self._store(email)
        ask = _fields(store.hget(SUBS_KEY, _ASK + grant))
        if not ask_id or ask.get("id") != ask_id or self._now() - float(ask["at"]) >= ASK_TTL:
            return False
        host = str(ask["host"])

        def edit(raw: str | None) -> str:
            hosts = _fields(raw)
            ok = [h for h in hosts.get("ok", []) if h != host]
            no = {h: at for h, at in hosts.get("no", {}).items() if h != host}
            if approve:
                ok.append(host)
            else:
                no[host] = self._now()
            return json.dumps({"ok": ok, "no": no})

        change_field(store, SUBS_KEY, _HOSTS + grant, edit)
        store.hdel(SUBS_KEY, _ASK + grant)
        action = "events_host_approve" if approve else "events_host_deny"
        audit_owner(action, app=app_tag(grant), host=host)
        return True

    # --- ending ----------------------------------------------------------------------------

    def subscriptions(self, email: str) -> list[dict[str, Any]]:
        """Dashboard: this person's live subscriptions, newest first. The address by its host
        only: the rest of it can be a secret."""
        out = []
        for sub_id, sub in self._live(self._rows(email)).items():
            state = _status(sub)
            out.append(
                {
                    "id": sub_id,
                    "grant": sub["grant"],
                    "event": sub["name"],
                    "title": EVENTS[sub["name"]].title if sub["name"] in EVENTS else sub["name"],
                    "host": inspect_url(sub["url"], None)[0],
                    "since": _iso(sub["made"]),
                    "until": _iso(sub["expires"]),
                    "working": state["active"] and not sub["fails"],
                    "suspended": not state["active"],
                    "last_sent": state["lastDeliveryAt"],
                    "last_error": state["lastError"],
                    "failing_since": state["failedSince"],
                }
            )
        return sorted(out, key=lambda row: str(row["since"]), reverse=True)

    def end(self, email: str, sub_id: str) -> bool:
        """Dashboard: the person ends one subscription. Nothing more is sent. False when it
        is not there."""
        _only_a_person()
        sub = self._parse(self._store(email).hget(SUBS_KEY, sub_id))
        if sub is None:
            return False
        self._store(email).hdel(SUBS_KEY, sub_id)
        audit_owner("events_end", app=app_tag(sub["grant"]), about=sub["name"])
        return True

    def unsubscribe(self, principal: Principal, name: str, url: str, arguments: str) -> bool:
        """The assistant ends one of its own."""
        email, grant = str(principal.email), str(principal.grant_id)
        sub_id = subscription_id(email, grant, url, name, arguments)
        store = self._store(email)
        sub = self._parse(store.hget(SUBS_KEY, sub_id))
        if sub is None:
            return False
        store.hdel(SUBS_KEY, sub_id)
        self._note(principal, "events_unsubscribe", "allow", "ok", name, "")
        return True

    def forget_app(self, email: str, grant: str) -> None:
        """An app was disconnected: its subscriptions, hosts and questions go."""
        store = self._store(email)
        for field, raw in store.hgetall(SUBS_KEY).items():
            sub = self._parse(raw)
            if field in (_HOSTS + grant, _ASK + grant, _NOTE + grant) or (
                sub is not None and sub["grant"] == grant
            ):
                store.hdel(SUBS_KEY, field)

    # --- sending ---------------------------------------------------------------------------

    def on_event(self, email: str, name: str, tag: str) -> None:
        """A new event. Sent now, by whatever caused it, which waits SEND_WAIT at most. What
        is not taken by then is sent by the next event or tick."""
        now = self._now()
        ids = [
            sub_id
            for sub_id, sub in self._live(self._rows(email)).items()
            if sub["active"]
            and (
                (sub["name"] == name and tag in ("*", app_tag(sub["grant"])) and not sub["next"])
                or 0 < sub["next"] <= now
            )
        ]
        if ids:
            wait([self._pool.submit(self._send, email, one) for one in ids], timeout=SEND_WAIT)

    def heard_by(self, email: str, grant: str) -> set[str]:
        """The events this assistant has sent to a web address now."""
        live = self._live(self._rows(email)).values()
        return {sub["name"] for sub in live if sub["active"] and sub["grant"] == grant}

    def may_hear(self, email: str, grant: str, name: str) -> bool:
        """Whether this assistant may hear of this event now."""
        principal = self.principal_of(grant)
        return (
            principal is not None
            and principal.email == email
            and self.offered(EVENTS[name].tool)
            and may_receive(principal, name)
        )

    def run(self, email: str, now: float, *, grant: str | None, deadline: float) -> bool:
        """`Due`: what earlier tries left, and what came while an assistant's hours were
        closed. True while the person has a live subscription."""
        rows = self._rows(email)
        live = self._live(rows)
        for field, raw in rows.items():
            sub = self._parse(raw)
            if sub is not None and sub["expires"] <= now:
                self._store(email).hdel(SUBS_KEY, field)
        ids = [
            sub_id
            for sub_id, sub in live.items()
            if sub["active"] and sub["next"] <= now and grant in (None, sub["grant"])
        ]
        left = max(deadline - self._now(), 0.0)
        wait([self._pool.submit(self._send, email, one) for one in ids], timeout=left)
        return bool(live)

    def _send(self, email: str, sub_id: str) -> None:
        try:
            with acting_as(email):
                for _ in range(_AT_ONCE):
                    if not self._send_next(email, sub_id):
                        return
        except Exception as exc:  # noqa: BLE001 - tried again at the next event or tick
            report_exception(exc, where="event webhook")

    def _send_next(self, email: str, sub_id: str) -> bool:
        """Send the next event of one subscription. False: there is nothing more to do now."""
        store = self._store(email)
        raw = store.hget(SUBS_KEY, sub_id)
        sub = self._parse(raw)
        now = self._now()
        if raw is None or sub is None or sub["expires"] <= now or not sub["active"]:
            return False
        if sub["next"] > now or float(sub.get("busy", 0)) > now:
            return False
        name, grant = str(sub["name"]), str(sub["grant"])
        principal = self.principal_of(grant)
        if (
            principal is None
            or principal.email != email
            or not self.offered(EVENTS[name].tool)
            or not may_receive(principal, name)
        ):
            # What it could hear of was taken away: send nothing, not even that it ended.
            store.hdel(SUBS_KEY, sub_id)
            who = principal.token_name if principal else None
            role = str(principal.role) if principal else None
            audit(
                tool="events_deliver",
                decision="deny",
                reason="events_access_ended",
                token_name=who,
                role=role,
                app=app_tag(grant),
                about=name,
            )
            return False
        if closed_now(principal, EVENTS[name].tool) is not None:
            return False
        tag = app_tag(grant)
        at = Place(str(sub["last"]), now)
        batch = self.log.read(
            email, name, tag, at, limit=1, with_person=may_receive(principal, "handoff.offered")
        )
        if not batch.events and not batch.truncated:
            if batch.passed >= HEAD:
                # Keep up with a log that others fill, so the place stays in it.
                self._settle(store, sub_id, None, last=batch.last)
            return False
        # What is sent: an event, or that some were lost.
        event = batch.events[0] if batch.events else None
        what = event.event_id if event else f"gap:{batch.last}"
        last = event.event_id if event else batch.last
        out = sub.get("out") or {}
        if out.get("what") != what:
            kind = "" if event else "gap_"
            out = {"what": what, "id": f"msg_{kind}{secrets.token_urlsafe(18)}"}
        held = json.dumps({**sub, "out": out, "busy": now + _HOLD})
        if not _swap(store, sub_id, raw, held):
            return True  # someone else has it now, or it changed: look again
        mail = "" if event is None else event.id if name == MAIL else event.mail
        if mail and self.claim_mark(mail) == "1":
            # Its wake-up already woke the assistant for this message.
            self._settle(store, sub_id, out, last=last)
            return True
        cursor = self.log.cursor(email, tag, name, str(sub["args"]), Place(last, now, now))
        shown = event.shown() if event else {"type": "gap"}
        body = json.dumps({**shown, "cursor": cursor}, separators=(",", ":"))
        failed, status = self._try(sub_id, sub, str(out["id"]), body)
        if mail:
            self.end_mark(mail, failed is None)
        if failed is None:
            self._settle(
                store,
                sub_id,
                out,
                last=last,
                sent=self._now(),
                fails=0,
                next=0,
                error=None,
                failing=None,
            )
            self._note(principal, "events_deliver", "allow", "ok", name, "")
            return True
        if status in _NOT_AGAIN:
            self._settle(store, sub_id, out, last=last, fails=0, next=0, error=failed)
            return True
        self._failed(store, sub_id, out, failed)
        self._note(principal, "events_deliver", "error", "events_not_delivered", name, "")
        return False

    def _try(
        self, sub_id: str, sub: dict[str, Any], message_id: str, body: str
    ) -> tuple[str | None, int]:
        """One post: what failed, or None, and the status (0 without an answer)."""
        try:
            keys = [secret_bytes(self._secret(sub, sub_id))]
            old = sub.get("old")
            if old and old["until"] > self._now():
                keys.append(secret_bytes(self._secret({**sub, "secret": old}, sub_id)))
            status, _answer = self._post(sub_id, str(sub["url"]), keys, message_id, body)
        except Exception as exc:  # noqa: BLE001 - any failure is one failed try
            logger.warning("an event webhook failed (%s)", type(exc).__name__)
            return _what_failed(exc), 0
        if 200 <= status < 300:
            return None, status
        # A redirect is not followed, and counts as an answer that is wrong.
        return ("http_5xx" if status >= 500 else "http_4xx"), status

    def _failed(self, store: KeyValueStore, sub_id: str, out: dict[str, str], error: str) -> None:
        def changes(sub: dict[str, Any]) -> dict[str, Any]:
            fails = int(sub["fails"]) + 1
            again = fails <= len(RETRY_AFTER)
            return {
                "fails": fails,
                "active": again,
                "next": self._now() + RETRY_AFTER[fails - 1] if again else 0,
                "error": error,
                "failing": sub.get("failing") or self._now(),
                "out": out,
            }

        self._settle(store, sub_id, out, work_out=changes)

    def _settle(
        self,
        store: KeyValueStore,
        sub_id: str,
        out: dict[str, str] | None,
        *,
        work_out: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        **changes: Any,
    ) -> None:
        """Write down how a try went, in the record as it is now: it may have been asked for
        again meanwhile. `out` is the message tried; if another is there, this one is old news."""

        def edit(raw: str | None) -> str | None:
            sub = self._parse(raw)
            if sub is None or (out is not None and sub.get("out") != out):
                return None
            new = {**sub, "out": None, "busy": 0, **changes}
            return json.dumps({**new, **work_out(sub)} if work_out else new)

        try:
            change_field(store, SUBS_KEY, sub_id, edit)
        except KeepsChangingError:
            logger.warning("could not note how an event webhook went; it is sent again")

    # --- records ---------------------------------------------------------------------------

    def _rows(self, email: str) -> dict[str, str]:
        return self._store(email).hgetall(SUBS_KEY)

    def _live(self, rows: dict[str, str]) -> dict[str, dict[str, Any]]:
        now = self._now()
        subs = ((field, self._parse(raw)) for field, raw in rows.items())
        return {f: sub for f, sub in subs if sub is not None and sub["expires"] > now}

    @staticmethod
    def _parse(raw: str | None) -> dict[str, Any] | None:
        """A subscription, or None for anything else in the hash."""
        sub = _fields(raw)
        needed = ("grant", "name", "url", "secret", "expires", "last", "active", "fails", "next")
        return sub if all(key in sub for key in needed) and sub["name"] in EVENTS else None

    def _secret(self, sub: dict[str, Any], sub_id: str) -> str:
        """The secret of a subscription. It opens for this subscription and address only."""
        record = {**sub["secret"], "scheme": _SCHEME, "url": sub["url"]}
        for kek in self._keks[:-1]:
            try:
                return open_record(record, kek, sub_id)
            except Exception:  # noqa: BLE001, S112 - sealed under the key before this one
                continue
        return open_record(record, self._keks[-1], sub_id)

    @staticmethod
    def _note(
        principal: Principal, what: str, decision: Any, reason: str, name: str, host: str
    ) -> None:
        audit(
            tool=what,
            decision=decision,
            reason=reason,
            token_name=principal.token_name,
            role=str(principal.role),
            app=app_tag(str(principal.grant_id)),
            about=name,
            host=host or None,
        )


def _only_a_person() -> None:
    if current_principal.get() is not None:
        raise PermissionError("only a person can do this, on the dashboard")


def _fields(raw: str | None) -> dict[str, Any]:
    try:
        return json_object(raw) if raw else {}
    except ValueError:
        return {}


def _swap(store: Any, field: str, old: str, new: str) -> bool:
    swap = getattr(store, "hreplace", None) or store.hswap
    return bool(swap(SUBS_KEY, field, old, new))


def _status(sub: dict[str, Any]) -> dict[str, Any]:
    sent, failing = sub.get("sent"), sub.get("failing")
    return {
        "active": bool(sub["active"]),
        "lastDeliveryAt": _iso(sent) if sent else None,
        "lastError": sub.get("error"),
        "failedSince": _iso(failing) if failing else None,
    }
