"""Moving what is stored from an old ENCRYPTION_KEY to the current one.

While ENCRYPTION_KEY_PREVIOUS is set, a record written with an old key is still opened
(store/wrappers.py `KeyRing`), and anything saved is written with the current key. This
pass rewrites the records nobody has saved since, so the old key can be taken away.

It walks the whole store and, for each value, signs a record again whose signature was
made with an old key, and encrypts again each piece of encrypted text an old key opens.
A piece keeps the purpose it was encrypted for (each has a key of its own), so nothing
that could not be opened as a sign-in before can be opened as one afterwards. Every
write is a compare-and-swap: a record that changes at that moment is left for the next
run, and one no key opens is left as it is.

Not covered, because it cannot be: files held in Blob (they expire within
DROP_HOLD_HOURS and open with either key until then) and the Terminal audit webhook's
secret (docs/incident-response.md).
"""

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .store.wrappers import KeyRing, SignedStore, purpose_fernet, ring_fernet

logger = logging.getLogger(__name__)

# Where a run that ran out of time goes on, and what the last whole pass found.
STATE_KEY = "meta:key_rotation"
# One run stops after this long, inside a serverless function's limit; the next goes on.
RUN_SECONDS = 20.0
# Every purpose something is encrypted for (each `purpose_fernet` call in this package;
# tests/test_key_rotation.py compares this list with the code).
PURPOSES = (
    "vault item",
    "mailbox",
    "mailbox-attachments",
    "drops",
    "drop file keys",
    "peer request text",
    "ask words",
    "org names",
    "oauth redirect",
    "event cursor",  # held by assistants, never stored: an old one opens while its key is known
    "tasks",
    "alarms",
    "handoffs",
)
# A Fernet token: version byte 0x80 and a timestamp, so it always starts like this.
_TOKEN = re.compile(r"gAAAA[A-Za-z0-9_-]{60,}={0,2}")
# Counters and cached public keys: nothing in them was made with a key.
_SKIP = ("rl:", "metrics:", "meta:", "oauth:wagjwks", "drops:blob:")


@dataclass
class RotationResult:
    changed: int = 0
    failed: int = 0
    finished: bool = False


class KeyRotation:
    def __init__(
        self, store: SignedStore, ring: KeyRing, *, clock: Callable[[], float] = time.monotonic
    ):
        self.store = store
        self.ring = ring
        self.clock = clock
        self._openers: list[tuple[Any, Any]] = []
        for old in ring.previous:
            self._openers.append((ring_fernet(old), ring_fernet(str(ring))))
            for purpose in PURPOSES:
                now = purpose_fernet(str(ring), purpose)
                self._openers.append((purpose_fernet(old, purpose), now))

    @property
    def needed(self) -> bool:
        return bool(self.ring.previous)

    def _again(self, text: str) -> str:
        """`text` with each token an old key opens encrypted with the current one."""

        def one(match: re.Match[str]) -> str:
            token = match.group(0).encode()
            for old, new in self._openers:
                try:
                    data = old.decrypt(token)
                    made = old.extract_timestamp(token)
                except Exception:  # noqa: BLE001, S112 - not this key
                    continue
                return str(new.encrypt_at_time(data, made).decode())
            return match.group(0)

        return _TOKEN.sub(one, text)

    def _value(self, key: str, field: str | None, raw: str) -> str | None:
        """What `raw` should be stored as, or None when it is fine as it is."""
        resigned = self.store.resign(key, field, raw)
        opened = self.store.verified(key, field, raw)
        if opened is None:
            return None  # signed with no key we know: not ours to touch
        changed = self._again(opened)
        if changed != opened:
            return self.store.sealed(key, field, changed) if self.store.is_signed(raw) else changed
        return resigned

    def _one(self, kind: str, key: str, result: RotationResult) -> None:
        inner = self.store.inner

        def settle(done: bool) -> None:
            if done:
                result.changed += 1
            else:
                result.failed += 1

        if kind == "string":
            raw = inner.get(key)
            new = self._value(key, None, raw) if raw is not None else None
            if raw is not None and new is not None:
                settle(bool(inner.swap(key, raw, new)))
        elif kind == "hash":
            for field, raw in inner.hgetall(key).items():
                new = self._value(key, field, raw)
                if new is not None:
                    settle(bool(inner.hswap(key, field, raw, new)))  # type: ignore[attr-defined]
        else:
            for raw in dict.fromkeys(inner.lrange(key, 0, -1)):
                new = self._again(raw)
                if new != raw:
                    settle(inner.lreplace(key, raw, new) > 0)

    def _state(self) -> dict[str, Any]:
        raw = self.store.get(STATE_KEY)
        try:
            state = json.loads(raw) if raw else {}
        except ValueError:
            state = {}
        # A run under other keys says nothing about these.
        if not isinstance(state, dict) or state.get("ring") != self._ring_id():
            return {}
        return state

    def _ring_id(self) -> str:
        return self.store.ring_id()

    def clean(self) -> bool:
        """A whole pass found nothing left under an old key."""
        return bool(self._state().get("clean"))

    def run(self, seconds: float = RUN_SECONDS) -> RotationResult:
        """One run: from where the last one stopped, for at most `seconds`."""
        result = RotationResult()
        if not self.needed:
            result.finished = True
            return result
        until = self.clock() + seconds
        state = self._state()
        after = str(state.get("after") or "")
        found = int(state.get("found") or 0)
        todo = sorted(
            (key, kind)
            for kind in ("string", "hash", "list")
            for key in self.store.scan_keys("", kind)
            if key > after and not key.startswith(_SKIP)
        )
        last = after
        for key, kind in todo:
            if self.clock() > until:
                break
            try:
                self._one(kind, key, result)
            except Exception as exc:  # noqa: BLE001 - one record must not stop the rest
                logger.warning("a stored record was not re-encrypted (%s)", type(exc).__name__)
                result.failed += 1
            last = key
        else:
            result.finished = True
        found += result.changed + result.failed
        note: dict[str, Any] = {"ring": self._ring_id()}
        if result.finished:
            note["clean"] = found == 0
        else:
            note.update(after=last, found=found)
        self.store.set(STATE_KEY, json.dumps(note, separators=(",", ":")))
        return result

    def job(self) -> int:
        """For the daily sweep: how many records were rewritten."""
        result = self.run()
        if result.failed:
            logger.warning(
                "%d stored records are still under an old key; the next run tries again",
                result.failed,
            )
        return result.changed
