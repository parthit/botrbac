"""Terminals and their login: the OAuth device flow (RFC 8628) and opaque tokens.

`botrbac login` asks for a device code, the person approves the short user code on
/device while signed in, and the CLI's polling then receives an access token (1 hour)
and a refresh token (90 days). Only `term:` keys are used, and these tokens are
accepted only on /api/terminal/*: /mcp never looks them up.
"""

import hashlib
import json
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from ..jsontext import json_object, record_of
from ..store.change import change_key
from .roles import DEFAULT_ROLE, TerminalRoles

logger = logging.getLogger(__name__)

DEVICE_TTL = 600
POLL_INTERVAL = 5
ACCESS_TTL = 3600
REFRESH_TTL = 90 * 24 * 3600
# A terminal's signing key lasts as long as the terminal (the store needs some expiry).
KEY_TTL = 10 * 365 * 24 * 3600
# A terminal's public sealing key (terminal/sealing_keys.py). Deleted with the terminal.
SEALING_KEY = "handoff:key:{terminal_id}"
MAX_TERMINALS = 50
# A reused refresh token is written to the owner's Activity at most this often per terminal.
REUSE_NOTE_EVERY = 3600
EDITABLE = frozenset({"name", "role_id"})
_USER_ALPHABET = "BCDFGHJKLMNPQRSTVWXZ"  # no vowels: codes never spell words
_META_MAX = 80


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _clean(value: Any, limit: int = _META_MAX) -> str:
    text = "".join(ch if ch.isprintable() else " " for ch in str(value or ""))
    return " ".join(text.split())[:limit]


def normalize_user_code(code: str) -> str:
    letters = "".join(ch for ch in code.upper() if ch in _USER_ALPHABET)
    return f"{letters[:4]}-{letters[4:8]}" if len(letters) == 8 else ""


@dataclass(frozen=True)
class Terminal:
    id: str
    email: str
    name: str
    hostname: str = ""
    os: str = ""
    version: str = ""
    role_id: str = DEFAULT_ROLE
    created_at: float = 0.0
    last_seen: float = 0.0
    queued: int = 0
    unguarded: list[str] = field(default_factory=list)
    # Agents whose pre-tool hook was installed and is now missing or switched off.
    hook_missing: list[str] = field(default_factory=list)
    # The computer's coverage report (terminal/coverage.py): agents found, agents hooked.
    coverage: dict[str, Any] = field(default_factory=dict)
    # When and how its signing key was registered: {"at": ts, "via": "login"|"refresh"}.
    # A key added at a refresh is shown to the owner: a stolen refresh token could add
    # one first and lock the real computer out (terminal.identity).
    key_registered: dict[str, Any] = field(default_factory=dict)
    # When a refresh token that already worked came back: {"at": ts}. Its tokens were
    # ended then, so the computer has to log in again.
    refresh_reuse: dict[str, Any] = field(default_factory=dict)


class DeviceError(Exception):
    """An RFC 8628 error code (authorization_pending, slow_down, access_denied, ...)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass
class Terminals:
    store: Any
    roles: TerminalRoles
    # Whether this email may still use the app (ALLOWED_EMAILS, account not deleted).
    signed_in: Callable[[str], bool] = lambda _email: True
    clock: Callable[[], float] = field(default=time.time)
    # Told of each computer that was disconnected, once it is: (its person, its id).
    on_revoked: Callable[[str, str], None] = lambda _email, _terminal: None

    # ---- device flow -----------------------------------------------------------

    def start(self, meta: dict[str, Any]) -> dict[str, Any]:
        device_code = secrets.token_urlsafe(32)
        letters = "".join(secrets.choice(_USER_ALPHABET) for _ in range(8))
        user_code = f"{letters[:4]}-{letters[4:]}"
        record = {
            "user_code": user_code,
            "status": "pending",
            "hostname": _clean(meta.get("hostname")),
            "os": _clean(meta.get("os")),
            "version": _clean(meta.get("version"), 20),
            "created": self.clock(),
            "last_poll": 0.0,
        }
        digest = _sha(device_code)
        self.store.set(f"term:device:{digest}", json.dumps(record), ex=DEVICE_TTL)
        self.store.set(f"term:usercode:{user_code}", digest, ex=DEVICE_TTL)
        return {
            "device_code": device_code,
            "user_code": user_code,
            "expires_in": DEVICE_TTL,
            "interval": POLL_INTERVAL,
        }

    def pending(self, user_code: str) -> tuple[str, dict[str, Any]] | None:
        code = normalize_user_code(user_code)
        digest = self.store.get(f"term:usercode:{code}") if code else None
        if not digest:
            return None
        raw = self.store.get(f"term:device:{digest}")
        if not raw:
            return None
        try:
            record = json_object(raw)
        except ValueError:
            return None
        if record.get("user_code") != code or self.store.get(f"term:device:{digest}:decision"):
            return None
        return digest, record

    def _decide(self, digest: str, code: str, decision: dict[str, Any]) -> bool:
        """Record approve or refuse, once per code: two people (or two tabs) deciding at
        the same moment can't both win. The device record itself is never rewritten, so
        a poll in flight can't undo the decision."""
        # The decision itself is the claim (SET NX), so there is no moment between
        # claiming and deciding in which a crash could leave the code stuck.
        key = f"term:device:{digest}:decision"
        if not self.store.set_if_absent(key, json.dumps(decision), ex=DEVICE_TTL):
            return False
        self.store.delete(f"term:usercode:{code}")
        return True

    def approve(self, email: str, user_code: str, role_id: str, name: str) -> Terminal | None:
        found = self.pending(user_code)
        if found is None:
            return None
        digest, record = found
        if not self.signed_in(email):
            return None
        role = self.roles.get(email, role_id)
        if role is None:
            raise ValueError("Pick one of your roles for this terminal.")
        if len(self.for_person(email)) >= MAX_TERMINALS:
            raise ValueError(f"You can connect at most {MAX_TERMINALS} terminals.")
        terminal = Terminal(
            id="t_" + secrets.token_hex(8),
            email=email,
            name=_clean(name) or record.get("hostname") or "Terminal",
            hostname=record.get("hostname", ""),
            os=record.get("os", ""),
            version=record.get("version", ""),
            role_id=role.id,
            created_at=self.clock(),
        )
        # Saved and listed before the decision, so a poll that sees "approved" always
        # finds a terminal the person can see and disconnect.
        self._save(terminal)
        self.store.hset(f"term:terminals:{email}", terminal.id, "1")
        decision = {"status": "approved", "terminal_id": terminal.id}
        if not self._decide(digest, record["user_code"], decision):
            # Someone else decided first: this terminal never existed.
            self.store.hdel(f"term:terminals:{email}", terminal.id)
            self.store.delete(f"term:terminal:{terminal.id}")
            return None
        return terminal

    def deny(self, user_code: str) -> bool:
        found = self.pending(user_code)
        if found is None:
            return False
        digest, record = found
        return self._decide(digest, record["user_code"], {"status": "denied"})

    def poll(self, device_code: str) -> dict[str, Any]:
        """Tokens once approved; otherwise raises DeviceError with the RFC 8628 code."""
        key = f"term:device:{_sha(device_code)}" if device_code else ""
        raw = self.store.get(key) if key else None
        if not raw:
            raise DeviceError("expired_token")
        decided = self.store.get(f"{key}:decision")
        try:
            record = json_object(raw)
            decision = json_object(decided) if decided else {}
        except ValueError:
            raise DeviceError("expired_token") from None
        if decision.get("status") == "denied":
            self.store.delete(key)
            raise DeviceError("access_denied")
        if decision.get("status") == "approved":
            # One use, even when two polls arrive together: the first to claim wins.
            if not self.store.set_if_absent(f"{key}:claimed", "1", ex=DEVICE_TTL):
                raise DeviceError("expired_token")
            self.store.delete(key)
            terminal = self.get(str(decision.get("terminal_id")))
            if terminal is None or not self._live(terminal):
                raise DeviceError("access_denied")
            return self._issue(terminal)
        # The last poll time has its own key, so polling never rewrites the record.
        now = self.clock()
        last = float(self.store.get(f"{key}:poll") or 0)
        # A second of slack: a client polling every 5 seconds lands a little early now
        # and then, and slow_down would make it wait 5 seconds longer from then on.
        too_soon = now - last < POLL_INTERVAL - 1
        remaining = max(1, int(DEVICE_TTL - (now - float(record.get("created") or now))))
        self.store.set(f"{key}:poll", str(now), ex=remaining)
        raise DeviceError("slow_down" if too_soon else "authorization_pending")

    # ---- tokens ----------------------------------------------------------------

    def _issue(self, terminal: Terminal) -> dict[str, Any]:
        access = "brt_at_" + secrets.token_urlsafe(32)
        refresh = "brt_rt_" + secrets.token_urlsafe(32)
        self.store.set(
            f"term:at:{_sha(access)}",
            json.dumps({"terminal_id": terminal.id}),
            ex=ACCESS_TTL,
        )
        self.store.set(f"term:rt:{_sha(refresh)}", terminal.id, ex=REFRESH_TTL)
        # The live refresh token is kept apart from the terminal record, so issuing
        # tokens never rewrites (and so never undoes) a role change or a rename.
        previous = self.store.get(self._rt_key(terminal.id))
        self.store.set(self._rt_key(terminal.id), _sha(refresh), ex=REFRESH_TTL)
        if previous and previous != _sha(refresh):
            self.store.delete(f"term:rt:{previous}")
        return {
            "access_token": access,
            "refresh_token": refresh,
            "token_type": "Bearer",
            "expires_in": ACCESS_TTL,
            "terminal_id": terminal.id,
        }

    def refresh_owner(self, refresh_token: str) -> str | None:
        """The terminal a refresh token was issued to (live or already used), for the
        token endpoint's per-terminal rate limit. None for one never issued."""
        if not refresh_token.startswith("brt_rt_"):
            return None
        digest = _sha(refresh_token)
        terminal_id = self.store.get(f"term:rt:{digest}") or self.store.get(
            f"term:rt:{digest}:used"
        )
        return terminal_id if terminal_id and terminal_id.startswith("t_") else None

    def refresh(self, refresh_token: str) -> dict[str, Any] | None:
        if not refresh_token.startswith("brt_rt_"):
            return None
        digest = _sha(refresh_token)
        terminal_id = self.store.get(f"term:rt:{digest}")
        if not terminal_id:
            self._note_reuse(digest)
            return None
        terminal = self.get(terminal_id)
        if terminal is None or not self._live(terminal):
            return None
        if self.store.get(self._rt_key(terminal.id)) != digest:
            return None
        if not self.signed_in(terminal.email):
            return None
        # Each refresh token works once, even for two requests at the same moment.
        if not self.store.set_if_absent(f"term:rt:{digest}:used", terminal.id, ex=REFRESH_TTL):
            self._note_reuse(digest)
            return None
        self.store.delete(f"term:rt:{digest}")
        return self._issue(terminal)

    def _note_reuse(self, digest: str) -> None:
        """A refresh token that already worked once came back: either a copy of it was
        taken, or the program retried. Whoever holds the newer tokens may be the thief,
        so the terminal's tokens are ended: its live refresh token is revoked and its
        access tokens stop working, and the computer has to log in again. The terminal
        record says when; the person's Activity gets it at most once an hour per
        terminal (so a flood of retries is not a flood of audit lines)."""
        terminal_id = self.store.get(f"term:rt:{digest}:used")
        terminal = self.get(terminal_id) if terminal_id and terminal_id != "1" else None
        if terminal is None:
            return
        self._end_tokens(terminal.id)
        self.touch(terminal.id, refresh_reuse={"at": self.clock()})
        if not self.store.set_if_absent(
            f"term:terminal:{terminal.id}:reuse_noted", "1", ex=REUSE_NOTE_EVERY
        ):
            return
        from ..audit import audit_owner
        from ..auth import current_actor

        token = current_actor.set(terminal.email)
        try:
            audit_owner(
                "terminal_refresh_reuse",
                "deny",
                reason="refresh_reuse",
                terminal=terminal.id,
                tokens="ended",
            )
        except Exception:  # noqa: BLE001 - the token is refused either way
            logger.warning("could not audit a reused terminal token")
        finally:
            current_actor.reset(token)

    @staticmethod
    def _ended_key(terminal_id: str) -> str:
        return f"term:terminal:{terminal_id}:ended"

    def _end_tokens(self, terminal_id: str) -> None:
        """Revoke the live refresh token, and refuse every access token issued so far
        (they are not listed, so a flag outlives the longest of them). No new tokens can
        be issued without the refresh token, so the terminal must log in again."""
        live = self.store.get(self._rt_key(terminal_id))
        if live:
            self.store.delete(f"term:rt:{live}")
        self.store.delete(self._rt_key(terminal_id))
        self.store.set(self._ended_key(terminal_id), str(self.clock()), ex=ACCESS_TTL + 60)

    def resolve(self, access_token: str) -> Terminal | None:
        if not access_token.startswith("brt_at_"):
            return None
        raw = self.store.get(f"term:at:{_sha(access_token)}")
        if not raw:
            return None
        try:
            terminal = self.get(str(json_object(raw).get("terminal_id")))
        except ValueError:
            return None
        if terminal is None or not self._live(terminal) or not self.signed_in(terminal.email):
            return None
        if self.store.get(self._ended_key(terminal.id)):
            return None  # a reused refresh token ended its tokens (_note_reuse)
        return terminal

    def _live(self, terminal: Terminal) -> bool:
        """Still on the person's list. Disconnecting removes it from the list first, so
        a record written back by an edit racing the disconnect still grants nothing."""
        return self.store.hget(f"term:terminals:{terminal.email}", terminal.id) is not None

    # ---- terminal records ------------------------------------------------------

    @staticmethod
    def _rt_key(terminal_id: str) -> str:
        return f"term:terminal:{terminal_id}:rt"

    @staticmethod
    def _pk_key(terminal_id: str) -> str:
        return f"term:terminal:{terminal_id}:pubkey"

    def signing_key_name(self, terminal_id: str) -> str:
        """Where `public_key` is kept, to read it together with something else."""
        return self._pk_key(terminal_id)

    def register_key(self, terminal_id: str, public_key: Any) -> bool:
        """The terminal's Ed25519 public key (botrbac_cli.identity), kept once: at login,
        or at the first refresh of a terminal that logged in before keys. It is never
        replaced, so whoever holds a token later cannot swap in a key of their own.
        Kept apart from the record the person edits, like the refresh token."""
        from botrbac_cli.identity import parse_public

        if parse_public(public_key) is None or self.get(terminal_id) is None:
            return False
        key = self._pk_key(terminal_id)
        return bool(self.store.set_if_absent(key, str(public_key), ex=KEY_TTL))

    def public_key(self, terminal_id: str) -> str | None:
        value = self.store.get(self._pk_key(terminal_id))
        return str(value) if value else None

    def _save(self, terminal: Terminal) -> None:
        self.store.set(f"term:terminal:{terminal.id}", json.dumps(asdict(terminal)))

    def touch(self, terminal_id: str, **seen: Any) -> None:
        """What the terminal itself reports (last_seen, version, unguarded). Kept apart from
        the record the person edits, so a terminal checking in can never undo a role
        change or a rename made on the website at the same moment."""
        allowed = {
            k: v
            for k, v in seen.items()
            if k
            in (
                "last_seen",
                "version",
                "queued",
                "unguarded",
                "hook_missing",
                "coverage",
                "key_registered",
                "refresh_reuse",
            )
        }
        if self.store.get(f"term:terminal:{terminal_id}") is None:
            return  # disconnected meanwhile: write nothing
        raw = self.store.get(f"term:terminal:{terminal_id}:seen")
        try:
            current = json_object(raw or "{}")
        except ValueError:
            current = {}
        current.update(allowed)
        # Expires on its own, so a check-in racing a disconnect leaves nothing behind.
        self.store.set(f"term:terminal:{terminal_id}:seen", json.dumps(current), ex=REFRESH_TTL)

    def get(self, terminal_id: str | None) -> Terminal | None:
        if not terminal_id or not terminal_id.startswith("t_") or ":" in terminal_id:
            return None
        raw = self.store.get(f"term:terminal:{terminal_id}")
        if not raw:
            return None
        try:
            data = json_object(raw)
            seen = self.store.get(f"term:terminal:{terminal_id}:seen")
            if seen:
                data.update(json_object(seen))
            return record_of(Terminal, data)
        except ValueError:
            return None

    def connected(self, terminal_id: str) -> Terminal | None:
        """The terminal, if it is still on its person's list (see _live)."""
        terminal = self.get(terminal_id)
        return terminal if terminal is not None and self._live(terminal) else None

    def owned(self, email: str, terminal_id: str) -> Terminal | None:
        terminal = self.get(terminal_id)
        return terminal if terminal is not None and terminal.email == email else None

    def for_person(self, email: str) -> list[Terminal]:
        out = [t for tid in self.store.hgetall(f"term:terminals:{email}") if (t := self.get(tid))]
        out.sort(key=lambda t: t.created_at, reverse=True)
        return out

    def update(self, email: str, terminal_id: str, **changes: Any) -> Terminal | None:
        """The person's own edits: name and role only."""
        bad = set(changes) - EDITABLE
        if bad:
            raise ValueError(f"not editable: {', '.join(sorted(bad))}")
        terminal = self.owned(email, terminal_id)
        if terminal is None:
            return None
        # Changed as the record is at this moment: a rename in one tab must not undo a role
        # chosen in another. What the terminal reports about itself is kept apart (touch).
        saved = change_key(
            self.store,
            f"term:terminal:{terminal_id}",
            lambda raw: json.dumps({**json_object(raw), **changes}) if raw else None,
        )
        updated = self.get(terminal_id) if saved is not None else None
        if updated is None or not self._live(updated):
            # Disconnected while this edit was in flight: don't leave the record behind.
            self.store.delete(f"term:terminal:{terminal_id}")
            return None
        return updated

    def revoke(self, email: str, terminal_id: str) -> bool:
        terminal = self.owned(email, terminal_id)
        if terminal is None:
            return False
        # Off the list first: from this moment no token for it resolves (see _live).
        self.store.hdel(f"term:terminals:{email}", terminal_id)
        live = self.store.get(self._rt_key(terminal_id))
        if live:
            self.store.delete(f"term:rt:{live}")
        self.store.delete(self._rt_key(terminal_id))
        self.store.delete(self._pk_key(terminal_id))
        self.store.delete(SEALING_KEY.format(terminal_id=terminal_id))
        self.store.delete(f"term:terminal:{terminal_id}:seen")
        self.store.delete(f"term:terminal:{terminal_id}")
        self.on_revoked(email, terminal_id)
        return True
