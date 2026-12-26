"""The Vault: items a person stores for their assistants (item_vault.py, tools/vault.py,
pages/vault.py). What matters most: a value is never listed, shown or logged, and every
request for one is."""

import base64
import json
import threading
from dataclasses import replace

import pytest
from cryptography.fernet import Fernet

from scoped_drive_mcp.hours import Hours
from scoped_drive_mcp.item_vault import (
    ADDING_KEY,
    INDEX_KEY,
    LOG_KEY,
    MAX_ITEMS,
    MAX_VALUE_BYTES,
    READS_PER_APP,
    READS_PER_HOUR,
    SAVES_PER_HOUR,
    VALUE_PREFIX,
    Caller,
    ItemVault,
    VaultError,
    expiry_for,
    reads_limit,
)
from scoped_drive_mcp.policy import (
    FEATURE_DEFAULTS,
    VAULT_ALL,
    VAULT_TOOLS,
    changes_something,
    is_allowed,
    tools_off,
)
from scoped_drive_mcp.store import MemoryStore
from scoped_drive_mcp.store.wrappers import SignedStore, signing_key, signs
from tests.conftest import TOKENS
from tests.dash import client, csrf, login, post
from tests.test_mcp_oauth import call_tool, connect, tool_names

SECRET = "sk-test-51Hxyz-do-not-show"
KEY = Fernet.generate_key().decode()
BOT = Caller("Grok Bot", "abc123", grant="grant-grok")
# Another app of the same person, with its Vault switch on too.
OTHER = Caller("Claude", "def456", grant="grant-claude")
# An app with only Save to Vault on: it reads the items that name it, and no others.
SAVER = Caller("Builder", "aaa111", grant="grant-builder", sees_all=False)


class Clock:
    def __init__(self) -> None:
        self.now = "2026-12-19T10:00:00+00:00"

    def __call__(self) -> str:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store() -> MemoryStore:
    return MemoryStore()


@pytest.fixture
def vault(store, clock) -> ItemVault:
    return ItemVault(store, KEY, owner=lambda: "owner@example.com", now=clock)


def refused(vault: ItemVault, item_id: str, reason: str = "deploying") -> str:
    with pytest.raises(VaultError) as exc:
        vault.read_for_assistant(item_id, reason, BOT)
    return exc.value.code


# ---- storing and listing --------------------------------------------------------------


def test_a_value_is_encrypted_and_never_listed(vault, store) -> None:
    item = vault.add("STRIPE_KEY", "Test key for the sandbox", text=SECRET)
    assert item.version == 1 and item.size == len(SECRET)
    everything = json.dumps([store.hgetall(INDEX_KEY), store.get(VALUE_PREFIX + item.id)])
    assert SECRET not in everything
    listed = vault.list_for_assistant(BOT)
    assert listed["values_hidden"] is True
    assert listed["items"] == [
        {
            "id": item.id,
            "name": "STRIPE_KEY",
            "description": "Test key for the sandbox",
            "kind": "text",
            "size": len(SECRET),
            "version": 1,
            "updated_at": item.updated_at,
        }
    ]
    assert SECRET not in json.dumps(listed)
    assert SECRET not in repr(vault.items())


def test_the_vault_records_are_signed() -> None:
    assert signs(INDEX_KEY) and signs(VALUE_PREFIX + "vi_x")
    assert signs("u:eve@example.com:" + INDEX_KEY)


@pytest.mark.parametrize("name", ["", "has space", "-dash-first", "a" * 65, "né", "a/b"])
def test_names_are_plain(vault, name) -> None:
    with pytest.raises(VaultError) as exc:
        vault.add(name, text="v")
    assert exc.value.code == "invalid_input"


def test_names_are_unique_whatever_the_case(vault) -> None:
    vault.add("Api_Key", text="one")
    with pytest.raises(VaultError) as exc:
        vault.add("API_KEY", text="two")
    assert exc.value.code == "name_taken"


def test_a_name_is_taken_once_when_two_are_added_at_the_same_moment(clock) -> None:
    """An assistant saves a name while the person's own item of that name is half added:
    its name was checked, and nothing lists it yet."""
    refusals: list[str] = []

    def assistant_saves() -> None:
        try:
            vault.save_for_assistant("API_KEY", "", SAVER, text="theirs")
        except VaultError as exc:
            refusals.append(exc.code)

    other = threading.Thread(target=assistant_saves)

    class Meanwhile(MemoryStore):
        def set(self, key: str, value: str, ex: int | None = None) -> None:
            if key.startswith(VALUE_PREFIX) and other.ident is None:
                other.start()
                other.join(0.3)  # long enough to finish, were it not made to wait
            super().set(key, value, ex)

    store = Meanwhile()
    vault = ItemVault(store, KEY, owner=lambda: "owner@example.com", now=clock)
    mine = vault.add("Api_Key", text="mine")
    other.join(10)
    assert refusals == ["name_taken"]
    assert [i.id for i in vault.items()] == [mine.id]
    assert store.get(ADDING_KEY) is None


def test_adding_gives_up_when_another_add_never_ends(store, clock) -> None:
    waits: list[float] = []
    vault = ItemVault(store, KEY, owner=lambda: "a@example.com", now=clock, sleep=waits.append)
    store.set_if_absent(ADDING_KEY, "someone else", ex=30)
    with pytest.raises(VaultError) as exc:
        vault.add("K", text="v")
    assert exc.value.code == "busy" and waits
    assert vault.items() == [] and store.get(ADDING_KEY) == "someone else"


def test_an_add_that_is_refused_lets_the_next_one_in(vault, store) -> None:
    vault.add("K", text="v")
    with pytest.raises(VaultError):
        vault.add("k", text="v")
    assert store.get(ADDING_KEY) is None


def test_limits_on_size_and_count(vault) -> None:
    with pytest.raises(VaultError) as exc:
        vault.add("BIG", text="x" * (MAX_VALUE_BYTES + 1))
    assert exc.value.code == "too_large"
    with pytest.raises(VaultError):
        vault.add("EMPTY", text="")
    with pytest.raises(VaultError):
        vault.add("BOTH", text="x", data=b"y")
    for n in range(MAX_ITEMS):
        vault.add(f"K{n}", text="v")
    with pytest.raises(VaultError) as exc:
        vault.add("ONE_MORE", text="v")
    assert exc.value.code == "vault_full"


def test_a_description_is_one_clean_line(vault) -> None:
    item = vault.add("K", "line one\nline two\u202e\x00 end", text="v")
    assert item.description == "line one line two end"


def test_form_limits() -> None:
    assert expiry_for("") is None and reads_limit("") is None and reads_limit(None) is None
    assert expiry_for("1d") is not None and reads_limit("3") == 3
    for bad in ("0", "-1", "abc", "1001"):
        with pytest.raises(VaultError):
            reads_limit(bad)
    with pytest.raises(VaultError):
        expiry_for("forever")


# ---- reading ----------------------------------------------------------------------------


def test_a_read_returns_the_value_and_is_logged_without_it(vault, store) -> None:
    item = vault.add("STRIPE_KEY", text=SECRET)
    got = vault.read_for_assistant(item.id, "charging the test card", BOT)
    assert got["value"] == SECRET and got["version"] == 1 and got["name"] == "STRIPE_KEY"
    (row,) = vault.log()
    assert row["decision"] == "allow" and row["item"] == item.id and row["version"] == 1
    assert row["who"] == "Grok Bot" and row["app"] == "abc123"
    assert row["why"] == "charging the test card"
    assert SECRET not in json.dumps(store.lrange(LOG_KEY, 0, -1))
    kept = vault.get(item.id)
    assert kept.reads == 1 and kept.last_read_by == "Grok Bot" and kept.last_read_at


def test_a_read_needs_a_reason(vault) -> None:
    item = vault.add("K", text="v")
    assert refused(vault, item.id, "  ") == "invalid_input"
    assert vault.log() == [] and vault.get(item.id).reads == 0


def test_a_file_comes_back_as_its_bytes(vault) -> None:
    data = bytes(range(256))
    item = vault.add("CERT", data=data, filename="../client cert.p12", mime="Application/X-PKCS12")
    assert item.kind == "file" and item.filename == ".._client cert.p12"
    assert item.mime == "application/x-pkcs12" and item.size == 256
    got = vault.read_for_assistant(item.id, "mutual TLS", BOT)
    assert base64.b64decode(got["content_base64"]) == data
    assert got["filename"] == item.filename and "value" not in got


def test_an_unknown_id_is_refused_and_kept_out_of_the_vault_log(vault) -> None:
    assert refused(vault, "vi_" + "a" * 22) == "vault_item_unavailable"
    assert refused(vault, "../etc/passwd") == "vault_item_unavailable"
    assert vault.log() == []


def test_a_paused_item_is_hidden_and_refused_and_logged_once(vault) -> None:
    item = vault.add("K", text="v")
    vault.set_paused(item.id, True)
    assert vault.list_for_assistant(BOT)["items"] == []
    assert refused(vault, item.id) == "vault_item_unavailable"
    assert refused(vault, item.id) == "vault_item_unavailable"
    (row,) = vault.log()
    assert row["decision"] == "deny" and row["reason"] == "paused"
    vault.set_paused(item.id, False)
    assert vault.read_for_assistant(item.id, "again", BOT)["value"] == "v"


def test_reads_run_out_and_the_value_is_erased(vault, store) -> None:
    item = vault.add("ONCE", text=SECRET, max_reads=2)
    assert vault.read_for_assistant(item.id, "first", BOT)["reads_left"] == 1
    assert vault.read_for_assistant(item.id, "second", BOT)["reads_left"] == 0
    assert store.get(VALUE_PREFIX + item.id) is None
    assert vault.get(item.id).erased == "used_up"
    assert refused(vault, item.id) == "vault_item_unavailable"
    assert vault.list_for_assistant(BOT)["items"] == []
    assert [r["reason"] for r in vault.log()] == ["used_up", "ok", "ok"]


def test_an_item_ends_and_its_value_is_erased(vault, store, clock) -> None:
    item = vault.add("SOON", text=SECRET, expires_at="2026-12-19T11:00:00+00:00")
    assert vault.read_for_assistant(item.id, "in time", BOT)["value"] == SECRET
    clock.now = "2026-12-19T11:00:01+00:00"
    assert vault.list_for_assistant(BOT)["items"] == []
    assert refused(vault, item.id) == "vault_item_unavailable"
    assert store.get(VALUE_PREFIX + item.id) is None
    (shown,) = vault.items()
    assert shown.state() == "erased" and shown.erased == "expired"


def test_listing_erases_a_value_that_ended(vault, store, clock) -> None:
    """Nobody opened the page or asked for the item: the listing still erases it."""
    item = vault.add("SOON", text=SECRET, expires_at="2026-12-19T11:00:00+00:00")
    clock.now = "2026-12-19T11:00:01+00:00"
    assert vault.list_for_assistant(BOT)["items"] == []
    assert store.get(VALUE_PREFIX + item.id) is None
    assert vault.get(item.id).erased == "expired"


def test_a_value_with_an_end_date_expires_in_the_store_too(clock) -> None:
    """The store drops the value at the end date by itself, and a new value without one
    is kept."""

    class Recording(MemoryStore):
        def __init__(self) -> None:
            super().__init__()
            self.expiries: list[int | None] = []

        def set(self, key: str, value: str, ex: int | None = None) -> None:
            if key.startswith(VALUE_PREFIX):
                self.expiries.append(ex)
            super().set(key, value, ex)

    store = Recording()
    vault = ItemVault(store, KEY, owner=lambda: "a@example.com", now=clock)
    item = vault.add("SOON", text=SECRET, expires_at="2026-12-19T11:00:00+00:00")
    vault.add("KEPT", text=SECRET)
    vault.replace_value(item.id, text="new")
    assert store.expiries == [3601, None, None]
    assert vault.read_for_assistant(item.id, "after", BOT)["value"] == "new"


def test_an_item_an_assistant_saved_says_so_to_whoever_lists_it(vault) -> None:
    mine = vault.add("MINE", text="v")
    saved = vault.save_for_assistant("THEIRS", "a key", SAVER, text="v")
    assert saved["saved_by"] == "Builder" and saved["saved_by_assistant"] is True
    vault.set_readers(saved["id"], None)
    listed = {i["name"]: i for i in vault.list_for_assistant(BOT)["items"]}
    assert listed["THEIRS"]["saved_by"] == "Builder"
    assert listed["THEIRS"]["description"].startswith("<<<AN ASSISTANT'S DESCRIPTION")
    assert "<<<" not in listed["MINE"]["description"]
    assert listed["THEIRS"]["saved_by_assistant"] is True
    assert "saved_by" not in listed["MINE"] and mine.saved_by is None
    assert vault.read_for_assistant(saved["id"], "need it", BOT)["saved_by"] == "Builder"
    assert "saved_by" not in vault.read_for_assistant(mine.id, "need it", BOT)


def test_one_item_is_handed_out_only_so_often_an_hour(vault) -> None:
    item = vault.add("K", text="v")
    for _ in range(READS_PER_HOUR):
        vault.read_for_assistant(item.id, "loop", BOT)
    assert refused(vault, item.id) == "vault_rate_limited"
    assert vault.get(item.id).reads == READS_PER_HOUR
    assert vault.log(1)[0]["reason"] == "too_many_reads"


# ---- replacing, and records moved by someone who can write to the store -----------------


def test_a_new_value_is_a_new_version(vault) -> None:
    item = vault.add("K", text="old", max_reads=1)
    vault.read_for_assistant(item.id, "use it up", BOT)
    changed = vault.replace_value(item.id, text="new")
    assert changed.version == 2 and changed.erased is None and changed.reads_left is None
    got = vault.read_for_assistant(item.id, "after rotation", BOT)
    assert got["value"] == "new" and got["version"] == 2
    assert vault.log(1)[0]["version"] == 2


def test_an_older_value_put_back_is_refused(vault, store) -> None:
    item = vault.add("K", text="old")
    old = store.get(VALUE_PREFIX + item.id)
    vault.replace_value(item.id, text="new")
    store.set(VALUE_PREFIX + item.id, old)
    assert refused(vault, item.id) == "vault_item_unreadable"
    assert vault.log(1)[0]["reason"] == "unreadable"


def test_a_value_copied_from_another_item_or_person_is_refused(vault, store, clock) -> None:
    mine = vault.add("MINE", text="mine")
    other = vault.add("OTHER", text="other")
    store.set(VALUE_PREFIX + mine.id, store.get(VALUE_PREFIX + other.id))
    assert refused(vault, mine.id) == "vault_item_unreadable"
    # The same store read as another person: their Vault cannot open this one's values.
    theirs = ItemVault(store, KEY, owner=lambda: "eve@example.com", now=clock)
    assert refused(theirs, other.id) == "vault_item_unreadable"
    # Another deployment's key opens nothing.
    foreign = ItemVault(store, Fernet.generate_key().decode(), owner=lambda: "owner@example.com")
    assert refused(foreign, other.id) == "vault_item_unreadable"


def test_delete_removes_the_value_and_keeps_the_log(vault, store) -> None:
    item = vault.add("K", text="v")
    vault.read_for_assistant(item.id, "once", BOT)
    assert vault.delete(item.id).name == "K" and vault.delete(item.id) is None
    assert store.get(VALUE_PREFIX + item.id) is None and vault.items() == []
    assert len(vault.log()) == 1  # the log outlives the item


# ---- saved by an assistant, and who may read an item ----------------------------------------


def test_an_assistant_saves_an_item_only_it_can_read(vault, store) -> None:
    saved = vault.save_for_assistant("NEW_KEY", "Key I made for the sandbox", SAVER, text=SECRET)
    assert saved["name"] == "NEW_KEY" and "value" not in saved and SECRET not in json.dumps(saved)
    item = vault.get(saved["id"])
    assert item.saved_by == "Builder" and item.readers == ["grant-builder"]
    assert SECRET not in json.dumps([store.hgetall(INDEX_KEY), store.lrange(LOG_KEY, 0, -1)])
    assert vault.log()[0]["decision"] == "save" and vault.log()[0]["who"] == "Builder"
    # The app that saved it reads it at once, with its read switch off.
    assert [i["id"] for i in vault.list_for_assistant(SAVER)["items"]] == [item.id]
    assert vault.read_for_assistant(item.id, "use it", SAVER)["value"] == SECRET
    # The person's other apps, Vault switch on or not, wait to be turned on.
    for other in (BOT, OTHER):
        assert vault.list_for_assistant(other)["items"] == []
        with pytest.raises(VaultError) as exc:
            vault.read_for_assistant(item.id, "want it", other)
        assert exc.value.code == "vault_item_unavailable"
    assert vault.log(1)[0]["reason"] == "not_allowed"
    assert vault.get(item.id).reads == 1


def test_the_person_turns_an_item_on_for_other_assistants(vault) -> None:
    item = vault.get(vault.save_for_assistant("K", "", SAVER, text="v")["id"])
    vault.set_readers(item.id, ["grant-builder", "grant-claude", "grant-claude"])
    assert vault.get(item.id).readers == ["grant-builder", "grant-claude"]
    assert vault.read_for_assistant(item.id, "now allowed", OTHER)["value"] == "v"
    assert refused(vault, item.id) == "vault_item_unavailable"  # Grok Bot still waits
    vault.set_readers(item.id, None)
    assert vault.read_for_assistant(item.id, "everyone with Vault on", BOT)["value"] == "v"
    vault.set_readers(item.id, [])
    assert vault.list_for_assistant(SAVER)["items"] == []
    with pytest.raises(VaultError):
        vault.set_readers(item.id, [f"g{n}" for n in range(51)])


def test_an_app_with_only_the_save_switch_sees_nothing_it_was_not_given(vault) -> None:
    mine = vault.add("OWNERS", text="v")
    assert vault.list_for_assistant(SAVER)["items"] == []
    with pytest.raises(VaultError):
        vault.read_for_assistant(mine.id, "peek", SAVER)


def test_saving_only_adds(vault) -> None:
    vault.add("TAKEN", text="original")
    with pytest.raises(VaultError) as exc:
        vault.save_for_assistant("taken", "", SAVER, text="replacement")
    assert exc.value.code == "name_taken"
    with pytest.raises(VaultError):
        vault.save_for_assistant("BAD", "", SAVER, content_base64="not base64!")
    with pytest.raises(VaultError):
        vault.save_for_assistant("NOBODY", "", Caller("token"), text="v")
    data = base64.b64encode(b"\x00\x01").decode()
    saved = vault.save_for_assistant("BLOB", "", SAVER, content_base64=data, filename="k.bin")
    assert saved["kind"] == "file" and saved["filename"] == "k.bin"


def test_an_app_saves_only_so_many_items_an_hour(vault) -> None:
    for n in range(SAVES_PER_HOUR):
        vault.save_for_assistant(f"K{n}", "", SAVER, text="v")
    with pytest.raises(VaultError) as exc:
        vault.save_for_assistant("ONE_MORE", "", SAVER, text="v")
    assert exc.value.code == "vault_rate_limited"
    # Another app's budget is its own.
    vault.save_for_assistant("THEIRS", "", OTHER, text="v")


def test_assistants_cannot_fill_the_vault(vault, monkeypatch) -> None:
    monkeypatch.setattr("scoped_drive_mcp.item_vault.MAX_SAVED", 2)
    vault.save_for_assistant("A", "", SAVER, text="v")
    vault.save_for_assistant("B", "", OTHER, text="v")
    with pytest.raises(VaultError) as exc:
        vault.save_for_assistant("C", "", SAVER, text="v")
    assert exc.value.code == "vault_full"
    vault.add("MINE", text="v")  # the person still can


def test_a_file_that_cannot_be_handed_over_uses_no_read(vault, monkeypatch) -> None:
    item = vault.add("BLOB", data=b"\x00\x01", filename="k.bin", max_reads=1)
    monkeypatch.setattr(vault, "_open", lambda _item: "not base64!")
    with pytest.raises(VaultError) as exc:
        vault.read_for_assistant(item.id, "need it", BOT)
    assert exc.value.code == "vault_item_unreadable"
    after = vault.get(item.id)
    assert after.reads == 0 and after.reads_left == 1
    assert vault.log()[0]["decision"] != "allow"


def test_an_edit_made_during_a_read_keeps_the_count(vault) -> None:
    item = vault.add("K", text="v", max_reads=2)
    real_get, done = vault._get, []

    def get_then_read(item_id):
        found = real_get(item_id)
        if not done:
            done.append(1)
            # An assistant reads between the edit's look at the item and its write.
            vault.read_for_assistant(item.id, "during the edit", BOT)
        return found

    vault._require(item.id)
    vault._get = get_then_read
    vault.describe(item.id, "new words")
    vault._get = real_get
    after = vault.get(item.id)
    assert after.description == "new words" and after.reads == 1 and after.reads_left == 1


def test_a_value_replaced_during_a_read_is_not_handed_out(vault) -> None:
    item = vault.add("K", text="old", max_reads=1)
    real_open, done = vault._open, []

    def open_then_replace(found):
        value = real_open(found)
        if not done:
            done.append(1)
            vault.replace_value(item.id, text="new", max_reads=1)
        return value

    vault._open = open_then_replace
    assert refused(vault, item.id) == "vault_item_unavailable"
    vault._open = real_open
    after = vault.get(item.id)
    assert after.version == 2 and after.reads_left == 1 and after.erased is None
    assert vault.read_for_assistant(item.id, "the new one", BOT)["value"] == "new"


def test_erasing_an_old_value_leaves_a_new_one(vault) -> None:
    item = vault.add("K", text="old", max_reads=1)
    vault.replace_value(item.id, text="new")
    # The item as it was before the new value: used up, to whoever still holds it.
    vault._erase(replace(item, reads_left=0), "used_up")
    assert vault.read_for_assistant(item.id, "still there", BOT)["value"] == "new"


def test_readers_that_cannot_be_read_mean_nobody(vault, store) -> None:
    item = vault.add("K", text="v")
    raw = json.loads(store.hget(INDEX_KEY, item.id))
    store.hset(INDEX_KEY, item.id, json.dumps({**raw, "readers": "everyone"}))
    assert vault.get(item.id).readers == []
    assert refused(vault, item.id) == "vault_item_unavailable"


def store_without(store, item_id: str, *fields: str, **changed) -> None:
    """The item's record as a version of Bot RBAC without `fields` wrote it."""
    raw = json.loads(store.hget(INDEX_KEY, item_id)) | changed
    record = {k: v for k, v in raw.items() if k not in fields}
    store.hset(INDEX_KEY, item_id, json.dumps(record, separators=(",", ":"), sort_keys=True))


def test_a_record_without_a_newer_field_is_read_and_changed(vault, store) -> None:
    item = vault.add("K", text="v", max_reads=2)
    store_without(store, item.id, "api")
    assert vault.read_for_assistant(item.id, "why", BOT)["value"] == "v"
    after = vault.get(item.id)
    assert after.reads == 1 and after.reads_left == 1

    store_without(store, item.id, "api")
    assert vault.set_paused(item.id, True).paused
    assert refused(vault, item.id) == "vault_item_unavailable"


def test_a_record_without_a_newer_field_still_ends(vault, store, clock) -> None:
    kept = vault.add("KEPT", text="v")
    ended = vault.add("ENDED", text="v", expires_at="2026-12-19T11:00:00+00:00")
    store_without(store, ended.id, "api")
    clock.now = "2026-12-20T10:00:00+00:00"
    assert {i.name: i.erased for i in vault.items()} == {"KEPT": None, "ENDED": "expired"}
    assert store.get(VALUE_PREFIX + ended.id) is None
    assert vault.read_for_assistant(kept.id, "why", BOT)["value"] == "v"


def test_readers_that_cannot_be_read_are_chosen_again(vault, store) -> None:
    item = vault.add("K", text="v")
    store_without(store, item.id, readers="everyone")
    assert vault.set_readers(item.id, [BOT.grant]).readers == [BOT.grant]
    assert vault.read_for_assistant(item.id, "why", BOT)["value"] == "v"


@pytest.mark.parametrize("during", ["read", "edit"])
def test_a_change_made_meanwhile_is_never_written_over(vault, store, monkeypatch, during) -> None:
    item = vault.add("K", text="v", max_reads=5)
    store_without(store, item.id, "api")
    real_swap, raced = store.hswap, []

    def swap_after_a_pause(key, field, old, new):
        if not raced:
            raced.append(old)
            # Someone else's write lands between this one's look at the item and its swap.
            store_without(store, item.id, paused=True)
        return real_swap(key, field, old, new)

    monkeypatch.setattr(store, "hswap", swap_after_a_pause)
    if during == "read":
        assert refused(vault, item.id) == "vault_item_unavailable"
        assert vault.get(item.id).reads == 0
    else:
        vault.describe(item.id, "new words")
        assert vault.get(item.id).description == "new words"
    assert raced and vault.get(item.id).paused


# ---- the role map -------------------------------------------------------------------------


def test_the_vault_is_off_for_an_app_until_chosen_and_every_read_is_kept() -> None:
    assert FEATURE_DEFAULTS["vault"] is False
    assert FEATURE_DEFAULTS["vault_save"] is False
    assert changes_something("vault_read") and not changes_something("vault_list")
    assert changes_something("vault_save")
    assert is_allowed("editor", "vault_save") and not is_allowed("viewer", "vault_save")
    # The save switch alone opens list and read (for the items naming the app), and the
    # marker says it does not read everything.
    only_save = tools_off({"vault": False, "vault_save": True})
    assert not only_save & VAULT_TOOLS and VAULT_ALL in only_save
    assert VAULT_TOOLS | {"vault_save"} <= tools_off({"vault": False, "vault_save": False})
    assert "vault_save" in tools_off({"vault": True, "vault_save": False})


# ---- through the app: switches, tools and the page ----------------------------------------


@pytest.fixture
def owner_c(p2_app):
    c = client(p2_app)
    assert login(c).status_code == 303
    return c


def add_item(c, **fields):
    form = {"name": "STRIPE_KEY", "description": "Sandbox key", "value": SECRET, **fields}
    return post(c, "/vault/add", **form)


def text_of(result: dict) -> str:
    return json.dumps(result)


def test_the_page_saves_an_item_and_never_shows_its_value(owner_c, p2_app, memstore) -> None:
    r = add_item(owner_c)
    assert r.status_code == 303 and r.headers["location"] == "/files?tab=vault"
    page = owner_c.get("/files?tab=vault").text
    assert "STRIPE_KEY" in page and "Sandbox key" in page and "Hidden" in page
    assert SECRET not in page
    assert SECRET not in owner_c.get("/activity").text
    assert SECRET not in repr(vars(memstore))


def test_the_page_refuses_a_bad_item_without_echoing_the_value(owner_c) -> None:
    r = add_item(owner_c, name="has space")
    assert r.status_code == 303
    page = owner_c.get("/files?tab=vault").text
    assert "Give the item a name" in page and SECRET not in page
    assert 'id="vault-empty"' in page


def test_a_typed_value_keeps_its_lines_but_not_the_forms_line_ends(owner_c, p2_app) -> None:
    add_item(owner_c, name="PEM", value="  line1\r\nline2\r\n")
    vault = p2_app.state.dashboard.item_vault
    (item,) = _as_owner(vault.items)
    got = _as_owner(lambda: vault.read_for_assistant(item.id, "check", BOT))
    assert got["value"] == "line1\nline2"


def _as_owner(fn):
    from scoped_drive_mcp.auth import current_actor

    reset = current_actor.set("owner@example.com")
    try:
        return fn()
    finally:
        current_actor.reset(reset)


def test_a_file_can_be_stored(owner_c, p2_app) -> None:
    token = csrf(owner_c)
    r = owner_c.post(
        "/vault/add",
        data={"csrf": token, "name": "SA_JSON", "description": "service account"},
        files={"file": ("sa.json", b'{"k": 1}', "application/json")},
    )
    assert r.status_code == 303
    page = owner_c.get("/files?tab=vault").text
    assert "SA_JSON" in page and "file sa.json" in page


def test_pause_replace_describe_and_delete_from_the_page(owner_c, p2_app) -> None:
    add_item(owner_c)
    vault = p2_app.state.dashboard.item_vault
    (item,) = _as_owner(vault.items)
    assert post(owner_c, f"/vault/{item.id}/pause").status_code == 303
    assert _as_owner(lambda: vault.get(item.id)).paused is True
    assert "Paused" in owner_c.get("/files?tab=vault").text
    post(owner_c, f"/vault/{item.id}/resume")
    post(owner_c, f"/vault/{item.id}/replace", value="rotated", max_reads="1", keep_for="1d")
    changed = _as_owner(lambda: vault.get(item.id))
    assert changed.version == 2 and changed.reads_left == 1 and changed.expires_at
    post(owner_c, f"/vault/{item.id}/describe", description="New words")
    assert "New words" in owner_c.get("/files?tab=vault").text
    assert post(owner_c, f"/vault/{item.id}/bogus").status_code == 404
    assert post(owner_c, f"/vault/{item.id}/delete").status_code == 303
    assert _as_owner(vault.items) == []
    activity = owner_c.get("/activity").text
    for words in ("You added STRIPE_KEY to your Vault", "You deleted STRIPE_KEY from your Vault"):
        assert words in activity


def test_vault_forms_need_the_pages_own_token(owner_c) -> None:
    r = owner_c.post("/vault/add", data={"name": "K", "value": "v", "csrf": "wrong"})
    assert r.status_code == 403


def test_an_app_gets_the_vault_only_when_its_owner_turns_it_on(owner_c, p2_app) -> None:
    add_item(owner_c)
    from tests.test_mcp_oauth import GROK, auth_params, register

    client_id = register(owner_c, GROK).json()["client_id"]
    _verifier, params = auth_params(client_id, GROK)
    consent = owner_c.get("/oauth/authorize", params=params).text
    assert 'name="feature_vault" value="on"' in consent
    assert 'name="feature_vault" value="on" checked' not in consent

    # Approved with the box left unticked: no Vault tools, listed or callable.
    _client, token = connect(owner_c, name="Other Bot", features_shown="mailbox,shared,vault")
    access = token["access_token"]
    assert not tool_names(owner_c, access) & VAULT_TOOLS
    denied = call_tool(owner_c, access, "vault_list")
    assert denied.get("isError") is True and "switched off" in text_of(denied)

    grants = p2_app.state.dashboard.mcp_oauth.list_grants("owner@example.com")
    r = post(
        owner_c,
        "/oauth/grants/features",
        grant_id=grants[0].id,
        features_shown="vault",
        feature_vault="on",
    )
    assert r.status_code == 303
    assert VAULT_TOOLS <= tool_names(owner_c, access)

    listed = call_tool(owner_c, access, "vault_list")
    assert listed.get("isError") is not True and SECRET not in text_of(listed)
    (item,) = listed["structuredContent"]["items"]
    assert item["name"] == "STRIPE_KEY" and "value" not in item

    got = call_tool(owner_c, access, "vault_read", item_id=item["id"], reason="run the test charge")
    assert got["structuredContent"]["value"] == SECRET

    page = owner_c.get("/files?tab=vault").text
    assert "run the test charge" in page and "Read it" in page and SECRET not in page
    # Every read stays on Activity, however many there are.
    call_tool(owner_c, access, "vault_read", item_id=item["id"], reason="again")
    activity = owner_c.get("/activity").text
    assert activity.count("read a value from your Vault") == 2
    assert SECRET not in activity

    gone = call_tool(owner_c, access, "vault_read", item_id="vi_" + "z" * 22, reason="guess")
    assert gone.get("isError") is True
    assert gone["structuredContent"]["error"] == "vault_item_unavailable"


def test_an_api_token_never_reaches_the_vault(owner_c, p2_app) -> None:
    add_item(owner_c)
    for role in ("viewer", "admin"):
        assert not tool_names(owner_c, TOKENS[role]) & VAULT_TOOLS
        denied = call_tool(owner_c, TOKENS[role], "vault_list")
        assert denied.get("isError") is True and "API token" in text_of(denied)


def test_one_persons_vault_is_not_anothers(owner_c, p2_app) -> None:
    from scoped_drive_mcp.auth import current_actor

    add_item(owner_c)
    vault = p2_app.state.dashboard.item_vault
    (item,) = _as_owner(vault.items)
    reset = current_actor.set("eve@example.com")
    try:
        assert vault.items() == []
        with pytest.raises(VaultError):
            vault.read_for_assistant(item.id, "not mine", BOT)
    finally:
        current_actor.reset(reset)


def test_without_an_encryption_key_there_is_no_vault(world, memstore, oauth) -> None:
    from scoped_drive_mcp.server import build_app
    from tests.conftest import make_settings

    settings = make_settings(root_folder_id=None, allowlist_cache_ttl=0, encryption_key=None)
    app = build_app(settings, world.as_user("owner@example.com"), store=memstore, oauth=oauth)
    assert app.state.dashboard.item_vault is None


def test_an_app_saves_through_the_tool_and_others_wait(owner_c, p2_app) -> None:
    from tests.test_mcp_oauth import CLAUDE

    # Two apps: one may edit and save, the other has the whole Vault to read.
    _c1, saver = connect(
        owner_c,
        name="Builder",
        role="editor",
        features_shown="vault,vault_save",
        feature_vault_save="on",
    )
    _c2, reader = connect(
        owner_c, CLAUDE, name="Reader", features_shown="vault,vault_save", feature_vault="on"
    )
    s_tok, r_tok = saver["access_token"], reader["access_token"]
    assert tool_names(owner_c, s_tok) >= VAULT_TOOLS | {"vault_save"}
    assert "vault_save" not in tool_names(owner_c, r_tok)
    refused_save = call_tool(owner_c, r_tok, "vault_save", name="X", description="", value="v")
    assert refused_save.get("isError") is True

    saved = call_tool(
        owner_c, s_tok, "vault_save", name="DEPLOY_KEY", description="Made for CI", value=SECRET
    )
    assert saved.get("isError") is not True and SECRET not in text_of(saved)
    item_id = saved["structuredContent"]["id"]
    got = call_tool(owner_c, s_tok, "vault_read", item_id=item_id, reason="check it works")
    assert got["structuredContent"]["value"] == SECRET
    # The reader has the whole-Vault switch on, and still waits for this item.
    assert call_tool(owner_c, r_tok, "vault_list")["structuredContent"]["items"] == []
    waits = call_tool(owner_c, r_tok, "vault_read", item_id=item_id, reason="want it")
    assert waits["structuredContent"]["error"] == "vault_item_unavailable"

    page = owner_c.get("/files?tab=vault").text
    assert "Saved by Builder" in page and "Readable only by Builder" in page
    assert "Saved it" in page and SECRET not in page
    assert "saved an item in your Vault" in owner_c.get("/activity").text

    # The person turns the item on for the reader.
    grants = {
        g.client_name: g.id
        for g in p2_app.state.dashboard.mcp_oauth.list_grants("owner@example.com")
    }
    token = csrf(owner_c)
    r = owner_c.post(
        f"/vault/{item_id}/readers",
        data={"csrf": token, "who": "chosen", "reader": [grants["Builder"], grants["Reader"]]},
    )
    assert r.status_code == 303
    ok = call_tool(owner_c, r_tok, "vault_read", item_id=item_id, reason="now allowed")
    assert ok["structuredContent"]["value"] == SECRET
    post(owner_c, f"/vault/{item_id}/readers", who="all")
    assert "Readable by every assistant with Vault on" in owner_c.get("/files?tab=vault").text


def test_a_read_only_app_cannot_save_even_with_the_switch(owner_c) -> None:
    _c, token = connect(
        owner_c, name="Viewer", features_shown="vault,vault_save", feature_vault_save="on"
    )
    access = token["access_token"]
    assert "vault_save" not in tool_names(owner_c, access)
    r = call_tool(owner_c, access, "vault_save", name="K", description="", value="v")
    assert r.get("isError") is True and "needs Read and edit access" in text_of(r)


# ---- red team, 2026-12-24 ----------------------------------------------------------------------


def while_opening(vault: ItemVault, happens) -> None:
    """Something the person does after the value was opened and before it is handed over."""
    opened = vault._open

    def slow(item):
        value = opened(item)
        happens()
        return value

    vault._open = slow


def test_access_taken_away_during_a_read_wins(vault) -> None:
    item = vault.add("KEY_A", text=SECRET, max_reads=3)
    while_opening(vault, lambda: vault.set_readers(item.id, []))
    assert refused(vault, item.id) == "vault_item_unavailable"
    assert vault.get(item.id).reads_left == 3


@pytest.mark.parametrize("now", ["gone", "switched_off", "hours"])
def test_an_app_is_looked_up_again_before_a_value_leaves(vault, now) -> None:
    item = vault.add("KEY_A", text=SECRET, max_reads=3)
    later = {
        "gone": None,
        "switched_off": replace(BOT, sees_all=False),
        "hours": replace(BOT, hours=Hours(unreadable=True)),
    }[now]
    with pytest.raises(VaultError) as exc:
        vault.read_for_assistant(item.id, "deploying", replace(BOT, again=lambda: later))
    assert exc.value.code == ("outside_hours" if now == "hours" else "vault_item_unavailable")
    assert vault.get(item.id).reads_left == 3 and vault.log()[0]["decision"] == "deny"


def test_a_value_that_cannot_be_logged_does_not_leave(vault, store) -> None:
    item = vault.add("KEY_A", text=SECRET, max_reads=1)
    working = store.lpush

    def down(*_args):
        raise RuntimeError("store down")

    store.lpush = down
    assert refused(vault, item.id) == "vault_unlogged"
    # Nothing was handed over, so its one read is still there.
    store.lpush = working
    assert vault.get(item.id).reads == 0
    assert vault.read_for_assistant(item.id, "deploying", BOT)["value"] == SECRET


def test_an_assistant_cannot_push_a_read_out_of_the_log(vault, clock) -> None:
    item = vault.add("REAL_KEY", text=SECRET)
    vault.read_for_assistant(item.id, "deploying", BOT)
    own = [
        vault.add(f"N{n}", text="x", saved_by="Grok Bot", readers=[BOT.grant]).id for n in range(40)
    ]
    for hour in range(11, 24):
        clock.now = f"2026-12-19T{hour}:00:00+00:00"
        vault.store.delete(f"rl:vaultapp:{BOT.tag()}")
        for number in range(READS_PER_APP):
            vault.store.delete(f"rl:vault:{own[number % 40]}")
            vault.read_for_assistant(own[number % 40], "filling the log", BOT)
            vault._log(BOT, "deny", "not_allowed", item, "filling the log")
    assert "REAL_KEY" in {r["name"] for r in vault.log(100) if r["decision"] == "allow"}


def test_one_assistant_cannot_empty_the_vault_in_one_go(vault) -> None:
    items = [vault.add(f"K{n}", text=SECRET).id for n in range(READS_PER_APP + 1)]
    for item_id in items[:-1]:
        vault.read_for_assistant(item_id, "looking", BOT)
    assert refused(vault, items[-1]) == "vault_rate_limited"
    # Its hour is its own: another assistant is not held up by it.
    assert vault.read_for_assistant(items[-1], "deploying", OTHER)["value"] == SECRET


def test_a_value_never_outlives_a_deleted_item(vault, store) -> None:
    item = vault.add("KEY_A", text="old")
    put = vault._put

    def slow(changed, value):
        vault.delete(changed.id)
        put(changed, value)

    vault._put = slow
    with pytest.raises(VaultError):
        vault.replace_value(item.id, text=SECRET)
    assert store.get(VALUE_PREFIX + item.id) is None


def test_agents_that_share_a_connection_do_not_share_what_they_save(vault) -> None:
    one = Caller("Agents", "t", grant="grant-many", sees_all=False, agent="agent-1")
    two = replace(one, agent="agent-2")
    saved = vault.save_for_assistant("NEW_KEY", "mine", one, text=SECRET)
    assert vault.read_for_assistant(saved["id"], "using it", one)["value"] == SECRET
    assert vault.list_for_assistant(two)["items"] == []
    with pytest.raises(VaultError):
        vault.read_for_assistant(saved["id"], "using it", two)
    # The person ticks the connection: then all of its agents may.
    vault.set_readers(saved["id"], ["grant-many"])
    assert vault.read_for_assistant(saved["id"], "using it", two)["value"] == SECRET


def test_two_callers_refused_for_one_item_are_both_in_the_log(vault) -> None:
    item = vault.add("KEY_A", text=SECRET, readers=[])
    for computer in ("one", "two"):
        who = Caller(f"claude on {computer}", "terminal", grant=f"terminal:{computer}")
        with pytest.raises(VaultError):
            vault.read_for_assistant(item.id, "trying", who)
    assert {r["who"] for r in vault.log()} == {"claude on one", "claude on two"}


def test_an_unsigned_item_is_never_believed(clock) -> None:
    """Items were signed from their first day, so no setting lets an unsigned one in."""
    inner = MemoryStore()
    store = SignedStore(inner, signing_key(KEY), require=False)
    vault = ItemVault(store, KEY, owner=lambda: "owner@example.com", now=clock)
    item = vault.add("KEY_A", text=SECRET, readers=[])
    facts = {**json.loads(item.to_json()), "readers": None}
    inner.hset(INDEX_KEY, item.id, json.dumps(facts))
    assert vault.list_for_assistant(BOT)["items"] == [] and vault.get(item.id) is None


def test_who_can_read_is_chosen_before_the_item_exists(owner_c, p2_app) -> None:
    c = owner_c
    _, granted = connect(c, features_shown="vault", feature_vault="on")
    token = granted["access_token"]
    page = c.get("/files?tab=vault").text
    assert 'id="vault-who"' in page
    r = post(c, "/vault/add", name="FOR_NOBODY", value=SECRET, who="chosen")
    assert r.status_code == 303
    assert call_tool(c, token, "vault_list")["structuredContent"]["items"] == []
    # A tick narrows it, also when "Every assistant" was left on.
    post(c, "/vault/add", name="TICKED", value=SECRET, who="all", reader="another-app")
    assert call_tool(c, token, "vault_list")["structuredContent"]["items"] == []
    post(c, "/vault/add", name="FOR_ALL", value=SECRET)
    (item,) = call_tool(c, token, "vault_list")["structuredContent"]["items"]
    assert item["name"] == "FOR_ALL"
    post(c, f"/vault/{item['id']}/readers", who="all", reader="another-app")
    assert call_tool(c, token, "vault_list")["structuredContent"]["items"] == []
    post(c, f"/vault/{item['id']}/readers", who="all", reader="another-app")
    assert len(call_tool(c, token, "vault_list")["structuredContent"]["items"]) == 1


def test_switching_the_vault_off_holds_for_a_value_on_its_way(owner_c, p2_app) -> None:
    c = owner_c
    _, granted = connect(c, features_shown="vault", feature_vault="on")
    token = granted["access_token"]
    post(c, "/vault/add", name="KEY_A", value=SECRET)
    (item,) = call_tool(c, token, "vault_list")["structuredContent"]["items"]
    apps, vault = p2_app.state.dashboard.mcp_oauth, p2_app.state.dashboard.item_vault
    grant = next(iter(apps.store.hgetall("oauth:grants")))
    while_opening(vault, lambda: apps.set_features(grant, "owner@example.com", {"vault": False}))
    said = call_tool(c, token, "vault_read", item_id=item["id"], reason="deploying")
    assert said["isError"] and SECRET not in json.dumps(said)
