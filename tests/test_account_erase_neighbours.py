"""Deleting an account, when somebody else's address contains its address, or an id of its
own stands in somebody else's records. Never too much and never too little.

An address may contain "|" and "#" (store/wrappers.py `usable_email`), which the store's
keys also use between an address and what follows it.
"""

import json

import pytest

from botrbac_server.account_erase import (
    UNCONFIRMED_KEY,
    end_connections,
    erase_account,
    erase_records,
)
from botrbac_server.auth import current_actor
from botrbac_server.bridge import Mailbox, MailboxError, as_assistant
from botrbac_server.bridge.attachments import AttachmentRights
from botrbac_server.bridge.common import Access, counted_as, split_address
from botrbac_server.bridge.mail import WAITS_PER_ACCOUNT
from botrbac_server.store import (
    EXTERNAL_ALLOWLIST_KEY,
    MemoryStore,
    SignedStore,
    TenantDirectory,
    usable_email,
)
from botrbac_server.tools.mailbox import reader_rights_lookup
from tests.conftest import EVE, OWNER_EMAIL
from tests.dash import client, login, post, sign_in
from tests.mail import READER, SENDER, THIRD, cross_pair, self_pair
from tests.test_account_erase import (  # noqa: F401
    CAROL,
    KEY,
    _digest,
    about_eve,
    directory_of,
    full,
    put,
    put_own,
    shared,
    snapshot,
    use_everything,
)
from tests.test_wake import HOOK, _wake_box

# Everyone here is a different person. The last two look the same: é as one character, and
# as an e with an accent after it.
PEOPLE = [
    EVE,
    f"x|{EVE}",
    f"x#{EVE}",
    f"{EVE.partition('@')[0]}|x@example.com",
    f"{EVE.partition('@')[0]}#x@example.com",
    f"|{EVE}",
    f"a|b#c|{EVE}",
    f'"x|eve"#{EVE}',
    "x#y@example.com",
    "x#z@example.com",
    "x@example.com",
    f"{EVE}.au",
    f"x{EVE}",
    f"x.{EVE}",
    "eve+a@example.com",
    "eve%@example.com",
    "ev_@example.com",
    "jos\u00e9@example.com",
    "jose\u0301@example.com",
]


def _hashed(email: str) -> str:
    return _digest(email)[:24]


def _about(store: MemoryStore, prefix: str, named: list[str]) -> None:
    """What one person's own store says about each of `named`."""
    for who in named:
        ask = json.dumps({"id": f"r{who}", "requester": who})
        store.set(f"{prefix}peerreq:r{_hashed(who)}", ask)
        store.set(f"{prefix}peer_requests:rate:{_hashed(who)}:5", "3")
        store.set(f"{prefix}peer_requests:open:file:abc:{_hashed(who)}", "r1")
        store.set(f"{prefix}first_read_seen:{who}", "1")
        store.lpush(f"{prefix}first_reads", json.dumps({"guest": who, "file": "x"}))
        store.lpush(f"{prefix}peer_requests:sent", json.dumps({"o": who, "id": "r1"}))
        store.set(f"{prefix}drops:outgoing:up{_hashed(who)}", who)
        store.hset(f"{prefix}drops:off", who, "1")
        store.hset(f"{prefix}drops:trusted", who, "2026")
        drop = f"d{_hashed(who)}"
        store.hset(f"{prefix}drops:index", drop, json.dumps({"id": drop, "from": who}))


def _world(people: list[str], admin: str, without: str = "") -> MemoryStore:
    """Every kind of record of everyone (tests/test_account_erase.py), and what each says
    about the others. `without` leaves one person out of it all."""
    store = MemoryStore()
    present = [p for p in people if p != without]
    for person in present:
        prefix = "" if person == admin else f"u:{person}:"
        put(store, shared(person, str(people.index(person))))
        put_own(store, prefix)
        for name in ("first_reads", "peer_requests:sent"):
            store.delete(prefix + name)
        _about(store, prefix, [p for p in present if p != person])
        everyone_else = [p for p in present if p != person]
        entry = {"id": "f", "name": "f", "audience": [*everyone_else, "someone@example.com"]}
        store.hset(prefix + EXTERNAL_ALLOWLIST_KEY, "f", json.dumps(entry))
    return store


def _settled(store: MemoryStore) -> dict[str, object]:
    """The store, without how a shared item's entry is laid out."""
    out = snapshot(store)
    for key, value in out.items():
        if key.endswith(EXTERNAL_ALLOWLIST_KEY):
            assert isinstance(value, dict)
            out[key] = sorted(json.loads(value["f"])["audience"])
    return out


@pytest.mark.parametrize("admin", [OWNER_EMAIL, f"x|{EVE}", f"x#{EVE}"])
@pytest.mark.parametrize("gone", PEOPLE)
def test_exactly_one_person_goes(gone: str, admin: str) -> None:
    """The store after an erase is the store as if that one person had never been there."""
    people = [*PEOPLE, *([admin] if admin not in PEOPLE else [])]
    assert all(usable_email(person) for person in people) and len(set(people)) == len(people)
    store = _world(people, admin)
    result = erase_records(TenantDirectory(store, admin, KEY), gone)
    assert result.complete and not result.failed
    assert _settled(store) == _settled(_world(people, admin, without=gone))


def test_a_name_that_is_somebody_elses_id_deletes_nothing() -> None:
    """Names an assistant chooses (a thread, a note, an event) may be anything, so also the
    id of another person's record."""
    store = MemoryStore()
    put(store, shared(CAROL, "3"))
    for own_id in ("link1", "msg1", "grant1", "att1", "t_1"):
        for key in (
            f"bridge:note:link3:{own_id}",
            f"bridge:task:link3:{own_id}",
            f"bridge:thread:link3:{own_id}",
            f"bridge:threadmsgs:link3:{own_id}",
            f"bridge:queued:bridge:threadmsgs:link3:{own_id}:msg3",
            f"bridge:idem:{CAROL}#grant3:{own_id}",
            f"term:seen:{CAROL}:{own_id}",
            f"term:nonce:t_3:{own_id}",
        ):
            store.set(key, "1")
        passed = json.dumps({"to": f"{CAROL}#grant3", "msg_id": "msg3"})
        store.set(f"bridge:passed:{CAROL}#grant3:{own_id}", passed)
    before = snapshot(store)
    put(store, shared(EVE, "1"))
    store.set("bridge:queued:bridge:threadmsgs:link1:thr3:msg1", "1")
    assert erase_records(directory_of(store), EVE).complete
    left = snapshot(store)
    assert left == before


def test_an_address_that_no_account_can_have_deletes_nothing() -> None:
    store = _world([EVE, CAROL, OWNER_EMAIL], OWNER_EMAIL)
    before = snapshot(store)
    for wrong in (f"x:{EVE}", "*@example.com", "ev?@example.com", "[e]ve@example.com", "", "eve"):
        assert not erase_records(directory_of(store), wrong).complete
    assert snapshot(store) == before


# ---- through the app ---------------------------------------------------------------------


def _box(store: MemoryStore) -> tuple[Mailbox, TenantDirectory]:
    directory = TenantDirectory(SignedStore(store, b"k" * 32), OWNER_EMAIL, KEY)
    box = Mailbox(directory.store, encryption_key=KEY, base_url="https://rbac.example.com")
    box.reader_rights = lambda _reader, _role: AttachmentRights(read=True)
    return box, directory


def _use_mailbox(box: Mailbox, email: str) -> tuple[str, str]:
    """A message with a file, opened by the other assistant. (the pairing, the file's link)"""
    rights = AttachmentRights(send=True, read=True)
    link = self_pair(box, email=email)
    file = {"filename": "a.txt", "mime_type": "text/plain", "content_text": f"for {email}"}
    with as_assistant(SENDER):
        sent = box.send_message(email, link, "hi", attachments=[file], rights=rights)
    with as_assistant(READER):
        got = box.get_attachment(email, sent["attachments"][0]["attachment_id"], rights)
    return link, got["download_url"].rpartition("/")[2]


@pytest.mark.parametrize("gone", [EVE, f"x|{EVE}", f"x#{EVE}"])
def test_what_the_mailbox_really_stored(gone: str) -> None:
    store = MemoryStore()
    box, directory = _box(store)
    people = [EVE, f"x|{EVE}", f"x#{EVE}"]
    used = {email: _use_mailbox(box, email) for email in people}
    assert erase_records(directory, gone).complete
    for email, (link, token) in used.items():
        if email != gone:
            assert box.open_download(token)[3] == f"for {email}".encode()
            assert [row["link_id"] for row in box.list_links(email)["links"]] == [link]
            with as_assistant(READER):
                assert box.list_inbox(email)["messages"]
        else:
            with pytest.raises(MailboxError):
                box.open_download(token)
    gone_too = erase_records(directory, [p for p in people if p != gone][0])
    assert gone_too.complete
    assert erase_records(directory, [p for p in people if p != gone][1]).complete
    # Only counters under a digest are left, and no download link.
    assert {key.rpartition(":")[0].split(":")[1] for key in store.scan_keys("")} <= {
        "attbytes",
        "attbytes-all",
        "attempts",
        "rate",
    }


@pytest.mark.parametrize("neighbour", [f"x|{EVE}", f"x#{EVE}"])
@pytest.mark.parametrize("by", ["herself", "the admin"])
def test_a_neighbour_keeps_using_the_app(full, oauth, neighbour: str, by: str) -> None:  # noqa: F811
    app, store = full
    admin, eve, _ = use_everything(app)
    oauth.accounts["near-code"] = (neighbour, True)
    near = client(app)
    sign_in(near, "near-code")
    assert neighbour in near.get("/settings").text
    keys = [key for key in store.scan_keys("") if neighbour in key]
    before = {key: value for key, value in snapshot(store).items() if key in keys}
    assert any(key.startswith("sdm:acct:sub:") for key in keys)
    if by == "herself":
        post(eve, "/settings/delete", email=EVE)
    else:
        post(admin, "/admin/reset-account", email=EVE, confirm="yes")
        assert "Everything stored for" in admin.get("/admin").text
    after = snapshot(store)
    assert {key: after.get(key) for key in keys} == before
    assert [k for k in store.scan_keys("") if EVE in k.replace(neighbour, "")] == []
    # Still signed in, and still the only Google account that can be.
    assert near.get("/settings").status_code == 200
    oauth.subs["near-code"] = "another-google-account"
    assert sign_in(client(app), "near-code").status_code == 403
    # The other way round: the neighbour's own deletion takes all of theirs.
    done = post(near, "/settings/delete", email=neighbour)
    assert done.headers["location"] == "/account-deleted"
    assert neighbour not in str({k: v for k, v in snapshot(store).items() if "activity" not in k})


# ---- reading an address ------------------------------------------------------------------


def test_the_person_and_the_assistant_in_a_mailbox_address() -> None:
    for email in PEOPLE:
        assert split_address(email) == (email, None)
        assert split_address(f"{email}#grant-1") == (email, "grant-1")
        assert counted_as(f"{email}#grant-1") == counted_as(email)
    assert len({counted_as(email) for email in PEOPLE}) == len(PEOPLE)


def test_one_persons_waits_do_not_use_up_anothers() -> None:
    box, _ = _box(MemoryStore())
    one, other = "x#y@example.com", "x#z@example.com"
    assert all(box._take_wait_slot(f"{one}#g{n}") for n in range(WAITS_PER_ACCOUNT))
    assert box._take_wait_slot(f"{one}#more") is None
    assert box._take_wait_slot(f"{other}#g") is not None


@pytest.mark.parametrize("email", [f"x|{EVE}", f"x#{EVE}"])
def test_pairing_with_another_person_works_and_needs_both(email: str) -> None:
    box, _ = _box(MemoryStore())
    link = cross_pair(box, email, CAROL, approve=False)
    box.decide(CAROL, link, "approve")
    assert box.list_links(CAROL)["links"][0]["status"] == "pending_approval"
    box.decide(email, link, "approve")
    assert box.list_links(CAROL)["links"][0]["status"] == "active"


def test_an_approval_counts_only_for_the_whole_address_and_its_kind() -> None:
    store = MemoryStore()
    box, _ = _box(store)
    joined = f"x|{EVE}"
    link = cross_pair(box, CAROL, joined)
    key = f"bridge:appr:{link}"
    assert box._approved(link, "a")
    for wrong in (
        f"2026|{EVE}|pair",
        "2026|x|pair",
        f"2026|{joined}|self",
        f"2026|{joined}|other",
        f"2026|{joined}|pair|pair",
        "2026||pair",
        "2026|",
    ):
        box.store.hset(key, "a", wrong)
        assert not box._approved(link, "a"), wrong
    # As stored before the kind was: for two people.
    box.store.hset(key, "a", f"2026|{joined}")
    assert box._approved(link, "a")


# ---- what a service did not confirm ------------------------------------------------------


@pytest.fixture
def cannot_finish(full, monkeypatch):  # noqa: F811
    """The app, with a store that refuses one delete until `mend()`."""
    app, store = full
    people = use_everything(app)
    real = store.delete

    def refuse(key: str):
        if key.endswith("items:index"):
            raise ConnectionError("storage went away")
        return real(key)

    monkeypatch.setattr(store, "delete", refuse)
    return app, store, people, lambda: monkeypatch.setattr(store, "delete", real)


def test_a_second_try_still_says_what_was_not_confirmed(cannot_finish, oauth) -> None:
    app, store, (_admin, eve, _), mend = cannot_finish
    oauth.revoke_fails = True
    post(eve, "/settings/delete", email=EVE)
    first = eve.get("/account-deleted").text
    assert "Not everything was deleted" in first and "Google Drive did not confirm" in first
    # Again without success, then with it: in another browser, with nothing left to revoke.
    oauth.revoke_fails = False
    for done in (False, True):
        if done:
            mend()
        again = client(app)
        sign_in(again, "eve-code")
        post(again, "/settings/delete", email=EVE)
        page = again.get("/account-deleted").text
        assert ("Your account is deleted" in page) is done
        assert "Google Drive did not confirm" in page
        assert "myaccount.google.com/permissions" in page
    assert about_eve(store) == {}
    assert not [key for key in store.scan_keys("") if UNCONFIRMED_KEY in key]
    # Whoever has the address next is not told about it.
    login(again, "eve-code")
    post(again, "/settings/delete", email=EVE)
    page = again.get("/account-deleted").text
    assert "Your account is deleted" in page and "did not confirm" not in page


def test_the_admin_is_told_again_too(cannot_finish, oauth) -> None:
    _app, store, (admin, _eve, _), mend = cannot_finish
    oauth.revoke_fails = True
    for _ in range(2):
        post(admin, "/admin/reset-account", email=EVE, confirm="yes")
        page = admin.get("/admin").text
        assert "Not everything stored" in page and "drive was removed here" in page
        oauth.revoke_fails = False
    mend()
    post(admin, "/admin/reset-account", email=EVE, confirm="yes")
    page = admin.get("/admin").text
    assert "Everything stored for" in page and "drive was removed here" in page
    assert not [key for key in store.scan_keys("") if UNCONFIRMED_KEY in key]


def test_a_later_answer_from_google_settles_it(cannot_finish, oauth) -> None:
    app, _store, (_admin, eve, _), mend = cannot_finish
    oauth.revoke_fails = True
    post(eve, "/settings/delete", email=EVE)
    oauth.revoke_fails = False
    mend()
    again = client(app)
    login(again, "eve-code")  # signs in and connects Drive again
    post(again, "/settings/delete", email=EVE)
    page = again.get("/account-deleted").text
    assert "Your account is deleted" in page and "did not confirm" not in page


def test_nothing_is_said_when_everything_was_confirmed(cannot_finish) -> None:
    _app, _store, (_admin, eve, _), _mend = cannot_finish
    post(eve, "/settings/delete", email=EVE)
    page = eve.get("/account-deleted").text
    assert "Not everything was deleted" in page and "did not confirm" not in page


def test_a_service_is_asked_even_when_the_rest_of_its_step_fails(
    full,  # noqa: F811
    oauth,
    monkeypatch,
) -> None:
    app, _store = full
    use_everything(app)
    ctx = app.state.dashboard

    def broken(_email=None):
        raise ConnectionError("storage went away")

    monkeypatch.setattr(ctx, "forget_folders", broken)
    before = len(oauth.revoked)
    ended = end_connections(ctx, EVE)
    assert ended.failed == ["drive"] and ended.done["drive"] == "revoked"
    assert len(oauth.revoked) == before + 1


def test_a_step_that_fails_outright_is_not_called_confirmed(full, monkeypatch) -> None:  # noqa: F811
    app, _store = full
    use_everything(app)
    ctx = app.state.dashboard

    def broken():
        raise ConnectionError("storage went away")

    monkeypatch.setattr(ctx, "disconnect_drive", broken)
    ended, erased = erase_account(ctx, EVE)
    assert erased.complete and ended.unconfirmed == ["drive"]
    assert current_actor.get() is None


def _wakeable() -> tuple[Mailbox, list[dict]]:
    posts: list[dict] = []
    return _wake_box(posts), posts


def test_a_wake_up_of_an_address_with_a_hash_sign_is_kept_under_its_app() -> None:
    you = f"x#{EVE}"
    box, posts = _wakeable()
    link = self_pair(box, email=you)
    first, second = HOOK + "one", HOOK + "two"
    with as_assistant(READER):
        box.set_webhook(you, first, sender_key="k" * 20)
        assert box.store.hgetall(f"bridge:hookapps:{you}") == {READER.grant_id: "1"}
    with as_assistant(SENDER):
        assert box.send_message(you, link, "hi")["wake"]["status"] == "sent"
    assert len(posts) == 1
    # Another target waits for the human, who can find it and say yes.
    with as_assistant(READER):
        box.set_webhook(you, second, sender_key="k" * 20)
        assert box.get_webhook(you)["url"] == first
    (ask,) = box.webhook_asks(you)
    assert ask["app"] == READER.grant_id and ask["now_url"] == first
    box.decide_webhook(you, ask["app"], ask["id"], approve=True)
    assert box.get_webhook(you, READER.grant_id)["url"] == second


def test_a_wake_up_removed_before_the_fix_is_still_asked_about() -> None:
    you = f"x#{EVE}"
    box, _posts = _wakeable()
    box.store.hset(f"bridge:hookwas:{you}", f"{EVE}#{READER.grant_id}", HOOK + "one")
    with as_assistant(READER):
        box.set_webhook(you, HOOK + "two", sender_key="k" * 20)
        assert not box.get_webhook(you)["configured"]
    assert len(box.webhook_asks(you)) == 1


@pytest.mark.parametrize("email", [EVE, f"x|{EVE}", f"x#{EVE}"])
def test_a_download_links_reader_is_looked_up_by_the_whole_address(email: str) -> None:
    asked: list[str] = []

    def standing(grant_id: str):
        asked.append(grant_id)
        return email, frozenset({"get_attachment"}), None

    lookup = reader_rights_lookup(standing, None)  # type: ignore[arg-type]
    assert lookup(f"{email}#g1", None) == AttachmentRights()
    assert asked == ["g1"]
    # Not with somebody else's app, nor without one.
    assert lookup(f"y{email}#g1", None) is None
    assert lookup(email, None) is None and asked == ["g1", "g1"]


# ---- files passed with a message (bridge/passing.py) -------------------------------------


def _passes(box: Mailbox, email: str) -> bool:
    """Whether the assistant that got the message may open the file named in it."""
    return box.was_passed(email, READER.grant_id, "doc")


def _pass_a_file(box: Mailbox, email: str) -> dict:
    link = self_pair(box, email=email)
    with as_assistant(SENDER):
        return box.send_message(email, link, "here", file_ids=["doc", "not-the-senders"])


def _passing_box(store: MemoryStore) -> tuple[Mailbox, TenantDirectory, list[str]]:
    """Every reader is limited to a file list, and the sender can open only `doc`."""
    box, directory = _box(store)
    asked: list[str] = []

    def access(grant_id: str) -> Access | None:
        asked.append(grant_id)
        return Access("viewer", "folder-b") if grant_id == READER.grant_id else None

    box.access_of = access
    box.can_open = lambda file_id: file_id == "doc"
    return box, directory, asked


@pytest.mark.parametrize("email", [EVE, f"x|{EVE}", f"x#{EVE}", f"a|b#c|{EVE}"])
def test_a_file_is_passed_to_that_persons_assistant_and_nobody_else(email: str) -> None:
    box, _directory, asked = _passing_box(MemoryStore())
    sent = _pass_a_file(box, email)
    assert sent["opened_for_reader"] == ["doc"]
    assert READER.grant_id in asked and not [g for g in asked if "@" in g]
    assert _passes(box, email)
    assert not box.was_passed(email, READER.grant_id, "not-the-senders")
    for grant_id in (SENDER.grant_id, THIRD.grant_id, f"{EVE}#{READER.grant_id}", ""):
        assert not box.was_passed(email, grant_id, "doc")
    for other in (*PEOPLE, "x", OWNER_EMAIL):
        assert other == email or not _passes(box, other)


@pytest.mark.parametrize("email", [f"x|{EVE}", f"x#{EVE}"])
def test_a_file_is_not_passed_between_people_or_to_no_assistant(email: str) -> None:
    box, _directory, _asked = _passing_box(MemoryStore())
    link = self_pair(box, email=email)
    me = f"{email}#{SENDER.grant_id}"
    for sender, to in (
        (me, f"{EVE}#{READER.grant_id}"),
        (me, f"x@example.com#{READER.grant_id}"),
        # The same up to the first "#", and another person.
        (me, f"x#other@example.com#{READER.grant_id}"),
        (me, email),
        (email, f"{email}#{READER.grant_id}"),
    ):
        message = {"link_id": link, "from": sender, "to": to, "file_ids": ["doc"]}
        box._choose_passed(message)
        assert "passed" not in message, (sender, to)


@pytest.mark.parametrize("gone", [EVE, f"x|{EVE}", f"x#{EVE}"])
def test_what_was_passed_goes_with_its_person_only(gone: str) -> None:
    store = MemoryStore()
    box, directory, _asked = _passing_box(store)
    people = [EVE, f"x|{EVE}", f"x#{EVE}"]
    for email in people:
        assert _pass_a_file(box, email)["opened_for_reader"] == ["doc"]
    assert erase_records(directory, gone).complete
    assert {email: _passes(box, email) for email in people} == {e: e != gone for e in people}
    left = store.scan_keys("bridge:passed:")
    assert sorted(left) == sorted(
        f"bridge:passed:{e}#{READER.grant_id}:doc" for e in people if e != gone
    )
