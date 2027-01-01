"""Registering a computer's public sealing key with the website, who can read it, and
`botrbac handoff keys`, from two computers of the real CLI against the real app."""

import dataclasses
import json
import secrets
import time

import pytest

from botrbac_cli import identity, protect, state
from botrbac_cli import main as cli
from botrbac_cli.api import Api, ApiError
from botrbac_cli.handoffs import keys, known, seal, words
from botrbac_cli.handoffs.seal import OUT, Computer, Own, Place, SealError
from botrbac_cli.main import main
from botrbac_server.account_data import account_data
from botrbac_server.server import build_app
from botrbac_server.store import MemoryStore, SignedStore
from botrbac_server.terminal import device
from botrbac_server.terminal.device import SEALING_KEY, Terminals
from botrbac_server.terminal.roles import TerminalRoles
from botrbac_server.terminal.sealing_keys import KeyRefused, SealingKeys
from tests import dash
from tests.conftest import BASE_URL, OWNER_EMAIL, make_settings
from tests.terminal_helpers import FakeApi, bearer, connect_terminal, http_client
from tests.test_store_backends import b, pg_store, redis_store  # noqa: F401 - the backends

EVE = "eve@example.com"
ZERO = "A" * 43 + "="


# ---- the record, on every store ------------------------------------------------------------


@pytest.fixture
def held(b):  # noqa: F811
    """SealingKeys over a signed store, with two connected computers of two people."""
    inner = b.store
    ns = f"{b.ns}"

    class Spaced:
        """Every key of this test under its own prefix, so tests share one server."""

        def __getattr__(self, name):
            method = getattr(inner, name)
            if name == "read_many":
                return lambda reads: method([(ns + key, field) for key, field in reads])
            return lambda key, *args, **kwargs: method(ns + key, *args, **kwargs)

    store = SignedStore(Spaced(), b"k" * 32)
    terminals = Terminals(store, TerminalRoles(store))
    made = []
    for email in (OWNER_EMAIL, EVE):
        started = terminals.start({"hostname": "pc"})
        made.append(terminals.approve(email, started["user_code"], "read-only", "pc"))
        assert terminals.register_key(made[-1].id, new_sign())
    return SealingKeys(store, terminals), made[0], made[1], Spaced()


EVIL = "t_" + "e" * 16


def stranger(email: str, computer_id: str) -> Own:
    sealing, signing = seal.X25519PrivateKey.generate(), seal.Ed25519PrivateKey.generate()
    text = identity.public_text
    return Own(Computer(email, computer_id, text(sealing), text(signing)), sealing, signing)


def new_seal() -> str:
    return identity.public_text(seal.X25519PrivateKey.generate())


def new_sign() -> str:
    return identity.public_text(seal.Ed25519PrivateKey.generate())


def test_a_key_is_kept_once_and_never_replaced(held):
    of, mine, _, _ = held
    key = new_seal()
    assert of.read(mine.id) is None
    assert of.register(mine, key) is True
    assert of.register(mine, key) is False  # said again after a lost answer
    with pytest.raises(KeyRefused, match="sealing_key_taken"):
        of.register(mine, new_seal())
    found = of.read(mine.id)
    assert found == {
        "email": OWNER_EMAIL, "id": mine.id, "name": "pc", "seal_key": key,
        "sign_key": of.terminals.public_key(mine.id),
    }  # fmt: skip
    assert keys.computer_from(found).id == mine.id


def test_only_the_same_person_reads_it_unless_something_widens_that(held):
    of, mine, eves, _ = held
    of.register(mine, new_seal())
    assert of.read_for(eves, mine.id) is None
    assert of.read_for(mine, eves.id) is None  # the same answer as for one without a key
    assert of.read_for(mine, "t_" + "0" * 16) is None and of.read_for(mine, "x:y") is None
    assert of.read_for(mine, mine.id) == of.read(mine.id)
    of.may_read = lambda caller, other: (caller.id, other.id) == (eves.id, mine.id)
    assert of.read_for(eves, mine.id) == of.read(mine.id)


@pytest.mark.parametrize(
    "key", [None, "", 5, {}, "A" * 43 + "=", "x" * 44, "AQ" + "A" * 41 + "=", "/" * 43 + "="]
)
def test_an_all_zero_low_order_or_malformed_key_is_not_registered(held, key):
    of, mine, _, _ = held
    with pytest.raises(KeyRefused, match="invalid_key"):
        of.register(mine, key)
    assert of.read(mine.id) is None


def test_a_removed_computer_has_no_key(held):
    of, mine, _, raw = held
    key = new_seal()
    of.register(mine, key)
    kept = raw.get(SEALING_KEY.format(terminal_id=mine.id))
    assert kept.startswith("s1.") and of.terminals.revoke(OWNER_EMAIL, mine.id)
    assert of.read(mine.id) is None and raw.get(SEALING_KEY.format(terminal_id=mine.id)) is None
    # One written back by a request that was already running, or by hand, is not read.
    with pytest.raises(KeyRefused, match="invalid_token"):
        of.register(mine, key)
    assert raw.get(SEALING_KEY.format(terminal_id=mine.id)) is None
    raw.set(SEALING_KEY.format(terminal_id=mine.id), kept)
    assert of.read(mine.id) is None and of.of_person(OWNER_EMAIL) == []


def test_a_record_written_by_hand_or_moved_is_not_a_key(held):
    of, mine, eves, raw = held
    of.register(eves, new_seal())
    name = SEALING_KEY.format(terminal_id=mine.id)
    raw.set(name, raw.get(SEALING_KEY.format(terminal_id=eves.id)))
    assert of.read(mine.id) is None  # signed for another place
    raw.set(name, json.dumps({"email": mine.email, "terminal_id": mine.id, "key": new_seal()}))
    assert of.read(mine.id) is None  # not signed


# ---- over the network --------------------------------------------------------------------------


@pytest.fixture
def site(world, memstore, oauth, monkeypatch):
    from botrbac_server.drive_client import FOLDER_MIME

    monkeypatch.setattr(device, "POLL_INTERVAL", 0)
    world.roots[EVE] = "eve-home"
    world.add("eve-home", "My Drive", FOLDER_MIME, [], owner=EVE)

    def drive_for(token: str):
        return world.as_user(token.removeprefix("rt-"))

    app = build_app(
        make_settings(google_oauth_refresh_token=None, allowlist_cache_ttl=0),
        store=memstore, owner_drive_factory=drive_for, bot_drive_factory=drive_for, oauth=oauth,
    )  # fmt: skip
    people = {}
    for email, code in ((OWNER_EMAIL, "owner-code"), (EVE, "eve-code")):
        people[email] = dash.client(app)
        dash.login(people[email], code)
    return app, people


class Laptop:
    """One computer: its own botrbac folder, logged in as `email` through the device flow."""

    def __init__(self, site, home, monkeypatch, email: str, name: str):
        self.app, people = site
        self.home, self.patch = home, monkeypatch
        self.requests: list[bytes] = []
        client = http_client(self.app)
        send = client.send

        def noted(request, **kwargs):
            self.requests.append(bytes(str(request.headers), "utf-8") + request.read())
            return send(request, **kwargs)

        client.send = noted
        self.client = client
        self.use()
        self.api = Api(BASE_URL, client=client)
        started = self.api.start_login(name, "Linux")
        browser, code = people[email], started["user_code"]
        token = dash.csrf(browser, f"/device?code={code}")
        data = {"csrf": token, "code": code, "role_id": "read-only", "name": name}
        assert browser.post("/device/approve", data=data).status_code == 303
        assert isinstance(self.api.poll_login(started["device_code"]), dict)
        assert cli.policy.refresh(self.api)
        self.id = state.read_json("credentials.json")["terminal_id"]

    def use(self) -> None:
        self.patch.setenv("BOTRBAC_HOME", str(self.home))
        self.patch.setattr(cli, "Api", lambda server=None: Api(server, client=self.client))

    def own(self):
        self.use()
        return keys.this_computer(self.api)


@pytest.fixture
def laptop(site, tmp_path, monkeypatch):
    def make(email: str, name: str) -> Laptop:
        return Laptop(site, tmp_path / name, monkeypatch, email, name)

    return make


def test_login_makes_both_keys_and_only_public_halves_leave(laptop, caplog, capsys):
    caplog.set_level("DEBUG")
    ann = laptop(OWNER_EMAIL, "ann")
    path = ann.home / identity.KEY_FILE
    assert path.stat().st_mode & 0o777 == 0o600
    record = json.loads(path.read_text())
    private = [record["private_key"], record["sealing_private_key"]]
    own = ann.own()
    assert identity.public_text(own.seal_private) == own.computer.seal_key
    assert ann.app.state.terminal.sealing_keys.read(ann.id)["seal_key"] == own.computer.seal_key
    assert main(["handoff", "keys"]) == 0 and main(["sync"]) == 0
    sent = b"".join(ann.requests).decode()
    assert own.computer.seal_key in sent
    for text in (sent, caplog.text, *capsys.readouterr(), repr(own), str(vars(ann.api))):
        assert not any(secret in text for secret in private)
    before = len(ann.requests)
    ann.api.share_sealing_key()
    assert len(ann.requests) == before  # once for each login


def test_a_login_from_before_gets_its_key_at_the_next_sync(laptop, capsys):
    ann = laptop(OWNER_EMAIL, "ann")
    record = json.loads((ann.home / identity.KEY_FILE).read_text())
    signing = record["public_key"]
    record.pop("sealing_private_key")
    record.pop("sealing_registered", None)
    state.write_json(identity.KEY_FILE, record)
    assert ann.app.state.terminal.sealing_keys.read(ann.id) is None
    assert main(["sync"]) == 0
    assert "Stopped" not in capsys.readouterr().out
    found = ann.app.state.terminal.sealing_keys.read(ann.id)
    assert found["seal_key"] == identity.public_text(identity.sealing_key())
    assert found["sign_key"] == signing == identity.ensure()["public_key"]
    assert (ann.home / identity.KEY_FILE).stat().st_mode & 0o777 == 0o600


def test_a_website_without_handoffs_does_not_stop_a_sync(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "h"))
    from botrbac_cli.queue import AuditQueue
    from botrbac_cli.sync import sync

    class Old(FakeApi):
        def share_sealing_key(self):
            raise ApiError(404, "not_found")

    assert sync(Old(), AuditQueue())["policy"] is True


# ---- registering must be signed by that computer ------------------------------------------------


def _post(c, issued, body: bytes, headers: dict, path: str = identity.SEALING_KEY_PATH):
    return c.post(path, content=body, headers={**bearer(issued), **headers})


def _signed(key, body: bytes, path: str = identity.SEALING_KEY_PATH, at: float = 0) -> dict:
    ts, nonce = str(int(at or time.time())), secrets.token_urlsafe(18)
    kid = identity.key_id(identity.public_text(key))
    text = identity.canonical("POST", path, body, ts, nonce, kid)
    signature = seal.base64.b64encode(key.sign(text)).decode()
    return {
        "X-Botrbac-Signature": "ed25519=" + signature, "X-Botrbac-Key-Id": kid,
        "X-Botrbac-Timestamp": ts, "X-Botrbac-Nonce": nonce,
        "Content-Type": "application/json",
    }  # fmt: skip


def test_registering_needs_this_computers_own_fresh_signature(site):
    app, people = site
    c = people[OWNER_EMAIL]
    terminals, of = app.state.terminal.terminals, app.state.terminal.sealing_keys
    mine, other = connect_terminal(c, name="a"), connect_terminal(c, name="b")
    my_key, other_key = (seal.Ed25519PrivateKey.generate() for _ in range(2))
    tid = mine["terminal_id"]
    body = json.dumps({"key": new_seal()}).encode()

    def refused(r, code: str) -> None:
        assert (r.status_code, r.json()["error"]) == (401, code)
        assert of.read(tid) is None

    # A computer that never gave a signing key cannot register, signed or not.
    refused(_post(c, mine, body, _signed(my_key, body)), "signature_required")
    terminals.register_key(tid, identity.public_text(my_key))
    terminals.register_key(other["terminal_id"], identity.public_text(other_key))
    refused(_post(c, mine, body, {}), "signature_required")
    refused(_post(c, mine, body, _signed(other_key, body)), "invalid_signature")
    # Another computer's signature relabelled with this one's key id.
    forged = {**_signed(other_key, body), "X-Botrbac-Key-Id": identity.key_id(
        identity.public_text(my_key))}  # fmt: skip
    refused(_post(c, mine, body, forged), "invalid_signature")
    # Signed for another path, another body, or too long ago.
    away = _signed(my_key, body, identity.VAULT_READ_PATH)
    refused(_post(c, mine, body, away), "invalid_signature")
    swapped = json.dumps({"key": new_seal()}).encode()
    refused(_post(c, mine, swapped, _signed(my_key, body)), "invalid_signature")
    old = _signed(my_key, body, at=time.time() - identity.WINDOW - 5)
    refused(_post(c, mine, body, old), "signature_expired")
    # Another computer's token with this one's signature registers nothing for either.
    good = _signed(my_key, body)
    refused(_post(c, other, body, good), "invalid_signature")
    assert of.read(other["terminal_id"]) is None

    assert _post(c, mine, body, good).json() == {"registered": True}
    assert of.read(tid)["seal_key"] == json.loads(body)["key"]
    again = _post(c, mine, body, good)
    assert (again.status_code, again.json()["error"]) == (401, "replayed_signature")
    # Nor does its own signature replace the key.
    r = _post(c, mine, swapped, _signed(my_key, swapped))
    assert (r.status_code, r.json()["error"]) == (409, "sealing_key_taken")
    for bad in (b"[]", b"{", json.dumps({"key": "A" * 43 + "="}).encode()):
        assert _post(c, mine, bad, _signed(my_key, bad)).status_code == 400
    large = b" " * 2000 + body
    assert _post(c, mine, large, _signed(my_key, large)).status_code == 413


def test_reading_keys_is_signed_too_and_only_for_the_same_person(laptop, site):
    ann, eve = laptop(OWNER_EMAIL, "ann"), laptop(EVE, "eve")
    ann.own()
    eve.own()
    assert [row["id"] for row in eve.api.sealing_keys()] == [eve.id]
    for wanted in (ann.id, "t_" + "0" * 16, "nonsense"):
        with pytest.raises(ApiError) as refused:
            eve.api.sealing_keys(wanted)
        assert (refused.value.status, refused.value.code) == (404, "not_found")
    creds = state.read_json("credentials.json")
    c = site[1][EVE]
    r = _post(c, creds, b"{}", {}, identity.SEALING_KEYS_PATH)
    assert (r.status_code, r.json()["error"]) == (401, "signature_required")
    assert c.get(identity.SEALING_KEYS_PATH).status_code in (404, 405)


def test_disconnecting_or_erasing_takes_the_key_away(laptop, site):
    app, people = site
    ann, eve = laptop(OWNER_EMAIL, "ann"), laptop(EVE, "eve")
    ann.own()
    key = eve.own().computer.seal_key
    store = app.state.dashboard.directory.store
    assert store.get(f"handoff:key:{eve.id}")
    # The person's copy of their data says it is there.
    mine = json.dumps(account_data(app.state.dashboard, EVE), default=str)
    assert key in mine and ann.own().computer.seal_key not in mine
    c = people[OWNER_EMAIL]
    r = c.post(f"/terminal/t/{ann.id}/revoke", data={"csrf": dash.csrf(c, "/terminal")})
    assert r.status_code == 303
    assert store.get(f"handoff:key:{ann.id}") is None
    assert store.get(f"handoff:key:{eve.id}")


# ---- two people, end to end ---------------------------------------------------------------------


def _between(site, *laptops) -> None:
    """What a handoff between them will allow: each reads the other's key."""
    ids = {laptop.id for laptop in laptops}
    site[0].state.terminal.sealing_keys.may_read = lambda one, two: {one.id, two.id} <= ids


def test_two_people_compare_seal_and_are_stopped_when_the_key_is_swapped(
    site, laptop, monkeypatch, capsys
):
    app, _ = site
    ann, eve = laptop(OWNER_EMAIL, "ann"), laptop(EVE, "eve")
    ann_own, eve_own = ann.own(), eve.own()
    _between(site, ann, eve)
    capsys.readouterr()

    ann.use()
    assert main(["handoff", "keys", "show", eve.id]) == 0
    on_anns = capsys.readouterr().out
    eve.use()
    assert main(["handoff", "keys", "show", ann.id]) == 0
    on_eves = capsys.readouterr().out
    shown = words.show(words.words(ann_own.computer, eve_own.computer))
    assert shown in on_anns and shown in on_eves and "not compared yet" in on_anns

    # An agent, or a script, cannot accept. A person who types anything else has not.
    ann.use()
    assert main(["handoff", "keys", "accept", eve.id]) == 1
    assert "needs a person" in capsys.readouterr().err
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "yes")
    assert main(["handoff", "keys", "accept", eve.id]) == 1 and not known.remembered()
    monkeypatch.setattr("builtins.input", lambda _prompt: "same")
    assert main(["handoff", "keys", "accept", eve.id]) == 0
    capsys.readouterr()
    assert main(["handoff", "keys"]) == 0
    assert f"{eve.id}  {EVE}  compared" in capsys.readouterr().out

    # Seal and open.
    them = keys.offered(ann.api, ann_own.computer, eve.id)
    assert known.check(ann_own.computer, them) is True
    place = Place("h_1", 1, OUT, 1)
    box = seal.seal(b"for eve", place, ann_own, them)
    eve.use()
    sender = keys.offered(eve.api, eve_own.computer, ann.id)
    assert known.check(eve_own.computer, sender) is False
    assert known.open_next(box, place, eve_own, sender) == b"for eve"

    # The website swaps Eve's key for one of its own.
    store, name = app.state.terminal.store, f"handoff:key:{eve.id}"
    record = json.loads(store.get(name))
    store.set(name, json.dumps({**record, "key": new_seal()}))
    ann.use()
    now = keys.offered(ann.api, ann_own.computer, eve.id)
    with pytest.raises(known.KeyStopped):
        known.check(ann_own.computer, now)
    assert main(["handoff", "keys"]) == 0
    assert "KEY CHANGED" in capsys.readouterr().out
    assert main(["handoff", "keys", "show", EVE]) == 1
    out = capsys.readouterr().out
    assert shown in out and words.show(words.words(ann_own.computer, now)) in out
    # Eve's own computer notices that the website's key for it is not the one it has.
    eve.use()
    assert main(["handoff", "keys"]) == 1
    assert "holds another key for this computer" in capsys.readouterr().err


def test_a_second_computer_and_a_removed_one(site, laptop, monkeypatch, capsys):
    app, _ = site
    ann, one, two = laptop(OWNER_EMAIL, "ann"), laptop(EVE, "one"), laptop(EVE, "two")
    ann_own, first, second = ann.own(), one.own().computer, two.own().computer
    _between(site, ann, one, two)
    ann.use()
    known.accept(ann_own.computer, keys.offered(ann.api, ann_own.computer, one.id))
    with pytest.raises(known.KeyStopped, match="another computer"):
        known.check(ann_own.computer, keys.offered(ann.api, ann_own.computer, two.id))
    assert words.words(ann_own.computer, first) != words.words(ann_own.computer, second)
    capsys.readouterr()
    assert main(["handoff", "keys", "show", two.id]) == 1
    assert "until you accept it" in capsys.readouterr().out
    # Removed on the website: there is no key to seal to any more.
    assert app.state.terminal.terminals.revoke(EVE, one.id)
    assert keys.offered(ann.api, ann_own.computer, one.id) is None
    assert main(["handoff", "keys"]) == 0
    assert f"{one.id}  {EVE}  no longer connected" in capsys.readouterr().out
    assert main(["handoff", "keys", "accept", one.id]) == 1
    assert main(["handoff", "keys", "show", "nobody"]) == 1
    assert main(["handoff", "keys", "show"]) == 1


@pytest.mark.parametrize("was_compared", [True, False])
def test_a_known_computer_with_another_key_and_another_address_stops(
    was_compared, tmp_path, monkeypatch
):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "home"))
    me, laptop_ = stranger(OWNER_EMAIL, "t_" + "1" * 16), stranger(OWNER_EMAIL, "t_" + "2" * 16)
    known.check(me.computer, laptop_.computer)
    if was_compared:
        known.accept(me.computer, laptop_.computer)
    swapped = stranger("nobody@example.com", laptop_.computer.id)
    with pytest.raises(known.KeyStopped):
        known.check(me.computer, swapped.computer)
    # Its old key under another address is no better. A person who compared the words ends it.
    moved = dataclasses.replace(laptop_.computer, email="nobody@example.com")
    with pytest.raises(known.KeyStopped, match="now says it is nobody@example.com's"):
        known.check(me.computer, moved)
    known.accept(me.computer, moved)
    assert known.remembered() == [(moved, True)] and known.check(me.computer, moved)


def test_a_website_that_answers_with_something_else_is_not_believed(laptop, monkeypatch, capsys):
    ann = laptop(OWNER_EMAIL, "ann")
    own = ann.own().computer
    row = {**dataclasses.asdict(own), "id": "t_" + "5" * 16, "email": EVE}
    for rows in ([], [row, row], [{**row, "id": "t_" + "6" * 16}], [{**row, "seal_key": ZERO}],
                 [{"id": row["id"]}]):  # fmt: skip
        monkeypatch.setattr(ann.api, "sealing_keys", lambda _id="", rows=rows: rows)
        with pytest.raises(SealError):
            keys.offered(ann.api, own, row["id"])


def test_logging_out_forgets_the_key_and_keeps_what_was_compared(laptop):
    ann = laptop(OWNER_EMAIL, "ann")
    own = ann.own()
    other = dataclasses.replace(own.computer, id="t_" + "5" * 16, seal_key=new_seal())
    known.accept(own.computer, other)
    assert main(["logout"]) == 0
    assert not (ann.home / identity.KEY_FILE).exists()
    assert known.remembered() == [(other, True)]
    assert main(["handoff", "keys"]) == 1


@pytest.mark.parametrize(
    "command",
    [
        "botrbac handoff keys accept t_0123456789abcdef",
        "botrbac --home /tmp/x handoff keys accept ben",
        "echo same | script -qc 'botrbac handoff keys accept ben' /dev/null",
        "python -m botrbac_cli handoff keys accept ben",
    ],
)
def test_an_agent_may_not_accept_a_key(command, tmp_path, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "h"))
    assert protect._says(command) == "botrbac handoff keys accept"
    assert protect._says("botrbac handoff keys show ben") is None


def test_nothing_is_read_from_an_empty_store():
    store = MemoryStore()
    of = SealingKeys(store, Terminals(store, TerminalRoles(store)))
    assert of.read("t_" + "0" * 16) is None and of.of_person(EVE) == []
