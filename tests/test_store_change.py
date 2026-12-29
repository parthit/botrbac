"""store/change.py: two changes at the same moment both count, also when the record is new."""

import json
import threading
from collections.abc import Callable
from typing import Any

import pytest

from botrbac_server.hours import Window
from botrbac_server.store import ActorStore, MemoryStore, PrefixedStore, SignedStore
from botrbac_server.store.change import KeepsChangingError, change_field, change_key
from tests.conftest import OWNER_EMAIL, FakeClock
from tests.test_mcp_oauth_refusals import connected, grant_id_of, server

SIGNED, PLAIN = ("oauth:hours:g1", "allowlist"), ("req:r1", "api_key_notes")


def stacks() -> dict[str, Callable[[], Any]]:
    def signed() -> SignedStore:
        return SignedStore(PrefixedStore(MemoryStore()), b"k" * 32, require=True)  # type: ignore[arg-type]

    return {
        "memory": MemoryStore,
        "signed": signed,
        "one person's": lambda: ActorStore(signed(), OWNER_EMAIL),  # type: ignore[arg-type]
    }


def meet_after_reading(monkeypatch, *names: str) -> None:
    """The first two reads end together: both requests have seen the record as it was."""
    both, turns = threading.Barrier(2, timeout=5), threading.Semaphore(2)

    def pausing(real: Callable[..., Any]) -> Callable[..., Any]:
        def read(self: MemoryStore, *args: Any) -> Any:
            found = real(self, *args)
            if turns.acquire(blocking=False):
                both.wait()
            return found

        return read

    for name in names:
        monkeypatch.setattr(MemoryStore, name, pausing(getattr(MemoryStore, name)))


def at_once(*calls: Callable[[], Any]) -> None:
    failed: list[BaseException] = []

    def run(call: Callable[[], Any]) -> None:
        try:
            call()
        except BaseException as exc:  # noqa: BLE001 - raised again below
            failed.append(exc)

    threads = [threading.Thread(target=run, args=(call,)) for call in calls]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert not failed, failed


def adding(word: str) -> Callable[[str | None], str]:
    return lambda raw: json.dumps([*json.loads(raw or "[]"), word])


@pytest.mark.parametrize("there", [False, True], ids=["new", "existing"])
@pytest.mark.parametrize("names", [SIGNED, PLAIN], ids=["signed", "plain"])
@pytest.mark.parametrize("stack", stacks())
def test_two_changes_at_once_both_count(monkeypatch, stack: str, names, there: bool) -> None:
    key, table = names
    store = stacks()[stack]()
    if there:
        store.set(key, '["first"]')
        store.hset(table, "f", '["first"]')
    with monkeypatch.context() as patched:
        meet_after_reading(patched, "get")
        at_once(*(lambda w=w: change_key(store, key, adding(w)) for w in ("a", "b")))
    with monkeypatch.context() as patched:
        meet_after_reading(patched, "hget")
        at_once(*(lambda w=w: change_field(store, table, "f", adding(w)) for w in ("a", "b")))
    wanted = sorted(["a", "b"] + ["first"] * there)
    assert sorted(json.loads(store.get(key))) == wanted
    assert sorted(json.loads(store.hget(table, "f"))) == wanted


def test_two_hours_set_at_once_on_an_app_without_any_are_both_kept(monkeypatch) -> None:
    o = server(MemoryStore())
    connected(o, "viewer")
    grant_id = grant_id_of(o)
    real, both = MemoryStore.get, threading.Barrier(2, timeout=5)
    turns = threading.Semaphore(2)

    def get(self: MemoryStore, key: str) -> str | None:
        found = real(self, key)
        if "hours" in key and turns.acquire(blocking=False):
            both.wait()
        return found

    monkeypatch.setattr(MemoryStore, "get", get)
    morning = Window("w1", "all", "05:00", "06:00", "America/New_York")
    evening = Window("w2", "all", "18:00", "19:00", "America/New_York")
    at_once(*(lambda w=w: o.add_window(grant_id, OWNER_EMAIL, w) for w in (morning, evening)))
    grant = o._grant(grant_id)
    assert grant is not None
    assert {w.id for w in o._hours(grant).windows} == {"w1", "w2"}


def test_a_change_keeps_the_time_a_record_has_left() -> None:
    clock = FakeClock()
    store = MemoryStore(clock=clock)
    store.set("req:r1", "[]", ex=60)
    clock.advance(30)
    change_key(store, "req:r1", adding("a"))
    assert store.get("req:r1") == '["a"]'
    clock.advance(31)
    assert store.get("req:r1") is None


def test_a_record_that_is_refused_can_still_be_replaced() -> None:
    """A damaged or unsigned record reads as missing. Its owner must be able to save a new one."""
    raw = MemoryStore()
    store = SignedStore(raw, b"k" * 32, require=True)
    raw.set("oauth:hours:g1", "unsigned")
    raw.hset("allowlist", "f", "unsigned")
    assert change_key(store, "oauth:hours:g1", adding("a")) == '["a"]'
    assert change_field(store, "allowlist", "f", adding("a")) == '["a"]'
    assert store.get("oauth:hours:g1") == store.hget("allowlist", "f") == '["a"]'


def test_a_record_someone_else_always_makes_first_is_said_and_not_written_over() -> None:
    class Losing(MemoryStore):
        def swap(self, key: str, old: str | None, new: str) -> bool:
            return False

    store = Losing()
    with pytest.raises(KeepsChangingError):
        change_key(store, "k", adding("a"))
    assert store.get("k") is None
