"""Changing ENCRYPTION_KEY without losing what it protects (key_rotation.py)."""

import ast
import json
from pathlib import Path

import pytest
from cryptography.fernet import Fernet, InvalidToken

from scoped_drive_mcp.key_rotation import PURPOSES, STATE_KEY, KeyRotation
from scoped_drive_mcp.server import build_app
from scoped_drive_mcp.store import (
    KEY_PREFIX,
    KeyRing,
    MemoryStore,
    PrefixedStore,
    SignedStore,
    purpose_fernet,
    signing_key,
)
from tests.conftest import EVE, make_settings
from tests.dash import client, login, post

SRC = Path(__file__).resolve().parents[1] / "src" / "scoped_drive_mcp"
OLD, NEW = Fernet.generate_key().decode(), Fernet.generate_key().decode()


def _signed(raw: MemoryStore, ring: KeyRing) -> SignedStore:
    return SignedStore(
        PrefixedStore(raw, KEY_PREFIX),
        signing_key(ring),
        require=True,
        previous=tuple(signing_key(key) for key in ring.previous),
    )


def _app(world, store, oauth, key: str, previous: str | None = None, **more):
    def drive_for(token: str):
        return world.as_user(token.removeprefix("rt-"))

    return build_app(
        make_settings(
            google_oauth_refresh_token=None,
            allowlist_cache_ttl=0,
            encryption_key=key,
            encryption_key_previous=previous,
            **more,
        ),
        store=store,
        owner_drive_factory=drive_for,
        bot_drive_factory=drive_for,
        oauth=oauth,
    )


def _use(app):
    c = client(app)
    login(c)
    post(c, "/vault/add", name="DB", value="the-saved-value", description="")
    post(c, "/grant", file_id="proj")
    return c


def test_every_purpose_the_code_encrypts_for_is_moved():
    used = set()
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            name = getattr(getattr(node, "func", None), "id", None)
            if name != "purpose_fernet" or len(node.args) != 2:
                continue
            if isinstance(node.args[1], ast.Constant):
                used.add(node.args[1].value)
            elif path.name != "key_rotation.py":
                used.add(ast.unparse(node.args[1]))
    named = {n for n in used if not n.isupper() and n != "purpose"}
    assert named <= set(PURPOSES), "add the new purpose to key_rotation.PURPOSES"


def test_a_new_key_with_the_old_one_named_keeps_everything_working(world, memstore, oauth):
    _use(_app(world, memstore, oauth, OLD))
    c = client(_app(world, memstore, oauth, NEW, OLD))
    login(c)
    assert "Projects" in c.get("/files?tab=allowed").text
    assert "DB" in c.get("/files?tab=vault").text


def test_after_the_pass_the_old_key_can_go(world, memstore, oauth):
    _use(_app(world, memstore, oauth, OLD))
    middle = _app(world, memstore, oauth, NEW, OLD)
    admin = client(middle)
    login(admin)
    assert "ENCRYPTION_KEY_PREVIOUS" in admin.get("/admin").text
    post(admin, "/admin/re-encrypt")
    page = admin.get("/admin").text
    assert "Finished. Everything stored now uses the current key" in page
    # The new key alone opens and verifies all of it: the binding, the list, the Vault.
    app = _app(world, memstore, oauth, NEW)
    c = client(app)
    login(c)
    assert "Projects" in c.get("/files?tab=allowed").text
    page = c.get("/files?tab=vault").text
    assert "DB" in page
    ctx = app.state.dashboard
    (item,) = ctx.item_vault.items()
    raw = ctx.item_vault.store.get(f"items:value:{item.id}")
    assert "the-saved-value" in purpose_fernet(NEW, "vault item").decrypt(raw.encode()).decode()
    assert ctx.drive_connected()
    assert "ENCRYPTION_KEY_PREVIOUS" not in client(app).get("/admin").text


def test_without_naming_the_old_key_nothing_of_it_is_trusted(world, memstore, oauth):
    _use(_app(world, memstore, oauth, OLD))
    c = client(_app(world, memstore, oauth, NEW))
    login(c)
    assert "Projects" not in c.get("/files?tab=allowed").text


def test_a_record_no_key_signed_is_left_as_it_is():
    raw = MemoryStore()
    _signed(raw, KeyRing(OLD)).hset("allowlist", "a", json.dumps({"id": "a"}))
    stranger = Fernet.generate_key().decode()
    _signed(raw, KeyRing(stranger)).hset("allowlist", "b", json.dumps({"id": "b"}))
    planted = raw.hget(KEY_PREFIX + "allowlist", "b")
    ring = KeyRing(NEW, previous=[OLD])
    store = _signed(raw, ring)
    rotation = KeyRotation(store, ring)
    assert rotation.run().changed == 1
    assert raw.hget(KEY_PREFIX + "allowlist", "b") == planted
    alone = _signed(raw, KeyRing(NEW))
    assert set(alone.hgetall("allowlist")) == {"a"}


def test_a_token_keeps_its_purpose_and_its_time():
    raw = MemoryStore()
    ring = KeyRing(NEW, previous=[OLD])
    store = _signed(raw, ring)
    token = purpose_fernet(OLD, "mailbox").encrypt_at_time(b"hello", 1_700_000_000).decode()
    store.set("items:value:x", token)
    KeyRotation(store, ring).run()
    moved = store.get("items:value:x")
    mailbox = purpose_fernet(NEW, "mailbox")
    assert mailbox.decrypt(moved.encode()) == b"hello"
    assert mailbox.extract_timestamp(moved.encode()) == 1_700_000_000
    with pytest.raises(InvalidToken):
        purpose_fernet(NEW, "vault item").decrypt(moved.encode())


def test_a_run_cut_short_goes_on_where_it_stopped_and_is_clean_only_after_a_full_pass():
    raw = MemoryStore()
    old = _signed(raw, KeyRing(OLD))
    for n in range(6):
        old.hset(f"u:{EVE}{n}:allowlist", "a", json.dumps({"id": "a"}))
    ring = KeyRing(NEW, previous=[OLD])
    store = _signed(raw, ring)
    ticks = iter(range(1000))
    rotation = KeyRotation(store, ring, clock=lambda: float(next(ticks)))
    first = rotation.run(seconds=3)
    assert 0 < first.changed < 6 and not first.finished and not rotation.clean()
    total = first.changed
    for _ in range(10):
        total += rotation.run(seconds=3).changed
        if rotation.clean():
            break
    assert total == 6 and rotation.clean()
    assert store.get(STATE_KEY)
    # What it says holds only for these keys.
    third = KeyRing(Fernet.generate_key().decode(), previous=[NEW])
    assert not KeyRotation(_signed(raw, third), third).clean()


def test_the_daily_sweep_does_it_too(world, memstore, oauth):
    _use(_app(world, memstore, oauth, OLD))
    secret = "s" * 32
    jobs = KEY_PREFIX + "metrics:job:sweep"
    c = client(_app(world, memstore, oauth, NEW, OLD, cron_secret=secret))
    done = c.get("/internal/sweep", headers={"Authorization": f"Bearer {secret}"})
    assert done.status_code == 200 and "old_key_records" in memstore.get(jobs)
    alone = _signed(memstore, KeyRing(NEW))
    assert alone.hgetall("allowlist")
    # Only while an old key is named.
    c = client(_app(world, memstore, oauth, NEW, cron_secret=secret))
    done = c.get("/internal/sweep", headers={"Authorization": f"Bearer {secret}"})
    assert done.status_code == 200 and "old_key_records" not in memstore.get(jobs)


def test_a_previous_key_that_is_not_a_key_stops_the_server():
    with pytest.raises(ValueError, match="ENCRYPTION_KEY_PREVIOUS|encryption_key_previous"):
        make_settings(encryption_key_previous="not a key")
