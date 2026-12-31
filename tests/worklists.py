"""Helpers for tests of tasks, alarms and watches: the stores they run on, callers and the
events they report."""

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from botrbac_server.auth import Principal, Role, current_actor, current_principal
from botrbac_server.store import ActorStore, PrefixedStore, RedisStore, SignedStore, signing_key
from botrbac_server.tasks import Tasks
from tests.conftest import ENCRYPTION_KEY, OWNER_EMAIL, FakeClock
from tests.test_store_backends import Backend, Resp

GROK, CLAUDE, CURSOR = "grant-grok", "grant-claude", "grant-cursor"
NAMES = {GROK: "Grok", CLAUDE: "Claude", CURSOR: "Cursor"}
FILE = "file-in-folder-a-000001"


@contextmanager
def calling(grant: str | None, email: str = OWNER_EMAIL) -> Iterator[None]:
    """A tool call by one connected app. `grant` None is an API token."""
    who = Principal(NAMES.get(grant or "", "API token"), Role.EDITOR, email, grant, None)
    if grant:
        who = Principal(f"{NAMES[grant]} (app)", Role.EDITOR, email, grant, NAMES[grant])
    principal, actor = current_principal.set(who), current_actor.set(email)
    try:
        yield
    finally:
        current_principal.reset(principal)
        current_actor.reset(actor)


class Heard(list[tuple[str, str, str, str, str]]):
    """What was reported. The same `once` again adds nothing, as in the real log."""

    def __call__(self, email: str, name: str, id: str, *, to: str, once: str) -> None:
        if not any(row[:2] == (email, name) and row[4] == once for row in self):
            self.append((email, name, id, to, once))

    def names(self) -> list[tuple[str, str]]:
        return [(name, to) for _, name, _, to, _ in self]


def person_store(b: Backend, inner: Any = None) -> ActorStore:
    """The per-person store as the server builds it, on one test's own keys."""
    prefixed = PrefixedStore(inner or b.store, b.ns)
    signed = SignedStore(prefixed, signing_key(ENCRYPTION_KEY), require=True)
    return ActorStore(signed, OWNER_EMAIL, strict=True)


def own_connection(b: Backend) -> Any:
    """A store of its own for one thread: the test's Redis client is one socket."""
    if not isinstance(b.store, RedisStore):
        return b.store
    store = RedisStore.__new__(RedisStore)
    store._redis = Resp(os.environ["TEST_REDIS_URL"])
    return store


def tasks_on(
    b: Backend,
    clock: FakeClock,
    heard: Heard | None = None,
    inner: Any = None,
    check_file: Callable[..., dict[str, Any] | None] = lambda *_: None,
) -> Tasks:
    return Tasks(
        person_store(b, inner),
        clock=clock,
        encryption_key=ENCRYPTION_KEY,
        check_file=check_file,
        emit=heard,
    )
