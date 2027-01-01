"""Limits (limits.py) through the running app: set on the dashboard by a person, met by an
assistant and by a paired person's assistant over /mcp, answered in the Inbox."""

import base64
import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor

import pytest

from botrbac_server import limits as limits_module
from botrbac_server.auth import current_actor, current_guest, current_principal
from botrbac_server.limits import LIMITS_KEY, READS, Subject
from botrbac_server.mcp_oauth import GRANTS_KEY
from botrbac_server.server import build_app
from botrbac_server.store import MemoryStore, PrefixedStore
from tests.conftest import EVE, OWNER_EMAIL, make_settings
from tests.dash import client, login, post
from tests.test_external_sharing import _pair
from tests.test_limits import w  # noqa: F401 (fixture: the three stores)
from tests.test_mcp_oauth import CLAUDE, GROK, call_tool, connect
from tests.test_peer_edit import _set
from tests.test_store_backends import pg_store  # noqa: F401 (fixture)


def data(result: dict) -> dict:
    return result["structuredContent"]


def refused(result: dict) -> str:
    assert result["isError"] is True, result
    return data(result)["error"]


class Home:
    """The owner with Claude connected and one folder allowed."""

    def __init__(self, app, world) -> None:
        self.app, self.world = app, world
        self.owner = client(app)
        assert login(self.owner).status_code == 303
        post(self.owner, "/grant", file_id="proj")
        _, token = connect(self.owner, CLAUDE, "Claude", role="editor")
        self.token = token["access_token"]
        self.book = app.state.dashboard.limits
        [grant] = app.state.dashboard.mcp_oauth.list_grants(OWNER_EMAIL)
        self.grant = grant.id
        self.name = f"app:{grant.id}"

    def call(self, tool: str, **arguments) -> dict:
        return call_tool(self.owner, self.token, tool, **arguments)

    def read(self) -> dict:
        return self.call("read_file", file_id="proj-notes")

    def set(self, name: str | None = None, **form) -> None:
        r = post(self.owner, "/limits/set", subject=name or self.name, **form)
        assert r.status_code == 303, r.text

    def limit(self, name: str | None = None):
        return self.book.read_all(OWNER_EMAIL).get(name or self.name)

    def used(self, kind: str, name: str | None = None) -> int:
        every = self.book.read_all(OWNER_EMAIL)
        return self.book.used(OWNER_EMAIL, every)[name or self.name][kind]

    def rows(self, action: str) -> list[dict]:
        token = current_actor.set(OWNER_EMAIL)
        try:
            rows = self.app.state.dashboard.activity.recent()
        finally:
            current_actor.reset(token)
        return [r for r in rows if r.get("action") == action]


@pytest.fixture
def home(p2_app, world) -> Home:
    return Home(p2_app, world)


def inbox_forms(c) -> list[dict[str, str]]:
    """The limit forms the Inbox offers, opened as a person would."""
    page = c.get("/inbox").text
    keys = set(re.findall(r"item=(limit(?::|%3A)[\w-]+)", page))
    assert len(keys) == 1, keys
    opened = c.get(f"/inbox?item={keys.pop()}").text
    out = []
    for action, body in re.findall(
        r'<form class="inline" method="post" action="(/limits/\w+)">(.*?)</form>', opened, re.S
    ):
        fields = dict(re.findall(r'name="(\w+)" value="([^"]*)"', body))
        label = re.search(r"<button[^>]*>([^<]+)</button>", body)
        assert label
        out.append({"action": action, "label": label.group(1), **fields})
    return out


def test_20_reads_then_ask_me(w, world, oauth) -> None:  # noqa: F811
    """The whole of it on each store: 25 reads at once, 20 work, one Inbox item, "Allow 20
    more", and an old form that allows nothing."""
    store = PrefixedStore(w.backend, f"t{w.email.split('@')[0]}:")
    settings = make_settings(root_folder_id=None, allowlist_cache_ttl=0)
    app = build_app(
        settings,
        world.as_user(OWNER_EMAIL),
        store=store,
        owner_drive_factory=lambda _: world.as_user(OWNER_EMAIL),
        oauth=oauth,
    )
    home = Home(app, world)
    home.set(reads="20", at_limit="ask")
    page = home.owner.get("/connections").text
    assert "20 reads, then ask me." in page and "0 of 20 reads" in page

    with ThreadPoolExecutor(25) as pool:
        results = list(pool.map(lambda _: home.read(), range(25)))
    good = [r for r in results if not r["isError"]]
    bad = [data(r) for r in results if r["isError"]]
    assert len(good) == 20 and all("project notes alpha" in data(r)["content"] for r in good)
    assert [b["error"] for b in bad] == ["limit_reached"] * 5
    for b in bad:
        assert b["ran_out"] == "reads" and b["asked"] is True
        assert b["retryable"] is False and b["action"] == "tell_human"
        assert "Do not call this again" in b["message"]
        assert "project notes" not in json.dumps(b)
    assert len(home.rows("limit_reached")) == 1

    more, stop = inbox_forms(home.owner)
    assert (more["label"], stop["label"]) == ("Allow 20 more", "Stop here")
    assert "Claude used up 20 reads" in home.owner.get("/inbox").text
    # Listing is free also now.
    assert home.call("list_folder", folder_id="proj")["isError"] is False

    activity = home.owner.get("/activity").text
    assert "You set a limit for Claude: 20 reads" in activity
    assert "Claude used up 20 reads. Your limit: 20 reads, then ask me." in activity

    old = {k: more[k] for k in ("subject", "period", "next")}
    assert post(home.owner, "/limits/more", **old).headers["location"] == "/inbox"
    period = home.limit().period
    assert home.read()["isError"] is False
    # The same form again, by a double click or from another tab.
    post(home.owner, "/limits/more", **old)
    post(home.owner, "/limits/stop", **old)
    assert home.limit().period == period and home.used(READS) == 1
    assert "used up" not in home.owner.get("/inbox").text
    assert len(home.rows("limit_more")) == 1


def test_stop_here_in_the_inbox(home: Home) -> None:
    home.set(reads="1")
    home.read()
    assert refused(home.read()) == "limit_reached"
    _, stop = inbox_forms(home.owner)
    post(home.owner, stop["action"], subject=stop["subject"], period=stop["period"])
    answer = home.read()
    assert refused(answer) == "limit_reached" and data(answer)["asked"] is False
    assert "used up" not in home.owner.get("/inbox").text
    page = home.owner.get("/connections").text
    assert "Stopped" in page and "Allow 1 more" in page


def test_a_refused_or_failed_read_uses_nothing(home: Home, monkeypatch) -> None:
    home.set(reads="1", changes="1")
    assert refused(home.call("read_file", file_id="priv-secret")) == "access_required"
    assert refused(home.call("read_file", file_id="proj-notes", offset=-5)) != "limit_reached"
    service = home.app.state.service

    def broken(*_args, **_kwargs):
        raise RuntimeError("the service said no")

    with monkeypatch.context() as m:
        m.setattr(service.drive, "download", broken, raising=False)
        m.setattr(service, "read_file", broken)
        assert refused(home.read()) == "internal_error"
    assert home.used("reads") == 0
    assert home.read()["isError"] is False
    assert refused(home.read()) == "limit_reached"


def test_changes_and_messages_count_apart(home: Home) -> None:
    home.set(changes="1")
    make = {"title": "One", "content": "hello", "parent_id": "proj"}
    assert home.call("create_doc", **make)["isError"] is False
    before = len(home.world.files)
    assert refused(home.call("create_doc", **make)) == "limit_reached"
    assert len(home.world.files) == before
    assert home.read()["isError"] is False


def test_bytes_over_the_limit_are_neither_handed_over_nor_written(home: Home) -> None:
    big = "x" * 1500
    made = home.call("upload_file", name="big.txt", mime_type="text/plain", content_text=big)
    file_id = data(made).get("id")
    if file_id is None:
        made = home.call(
            "upload_file",
            name="big.txt",
            mime_type="text/plain",
            content_text=big,
            parent_id="proj",
        )
        file_id = data(made)["id"]
    subject = Subject(OWNER_EMAIL, "app", home.grant, marked=True)
    home.book.set(subject, reads=5, changes=5, bytes=1000)
    answer = home.call("read_file", file_id=file_id)
    assert refused(answer) == "limit_reached" and data(answer)["ran_out"] == "bytes"
    assert big[:50] not in json.dumps(answer)
    # Neither the read nor the bytes were used up.
    assert home.used("reads") == 0 and home.used("bytes") == 0
    before = len(home.world.files)
    write = home.call(
        "upload_file", name="b2.txt", mime_type="text/plain", content_text=big, parent_id="proj"
    )
    assert refused(write) == "limit_reached" and len(home.world.files) == before
    assert home.used("changes") == 0


def test_an_upload_in_pieces_is_one_change_and_its_bytes_count_before_it_is_written(
    home: Home,
) -> None:
    body = b"y" * 900
    subject = Subject(OWNER_EMAIL, "app", home.grant, marked=True)

    def upload() -> dict:
        started = data(
            home.call(
                "start_upload",
                name="up.txt",
                mime_type="text/plain",
                size=len(body),
                sha256=hashlib.sha256(body).hexdigest(),
                parent_id="proj",
            )
        )
        size = started["chunk_size"]
        for n in range(started["chunk_count"]):
            piece = base64.b64encode(body[n * size : (n + 1) * size]).decode()
            sent = home.call(
                "append_chunk", upload_id=started["upload_id"], index=n, content_base64=piece
            )
            assert sent["isError"] is False, sent
        return home.call("finish_upload", upload_id=started["upload_id"])

    home.book.set(subject, changes=2, bytes=1000)
    assert upload()["isError"] is False
    assert home.used("changes") == 1 and home.used("bytes") == len(body)
    before = len(home.world.files)
    second = upload()
    assert refused(second) == "limit_reached" and data(second)["ran_out"] == "bytes"
    assert len(home.world.files) == before and home.used("changes") == 1


def test_after_the_end_every_call_is_refused(home: Home, monkeypatch) -> None:
    home.set(reads="5", ends="24h")
    assert home.read()["isError"] is False
    real = home.book.clock
    monkeypatch.setattr(home.book, "clock", lambda: real() + 24 * 3600 + 1)
    for answer in (home.read(), home.call("list_folder", folder_id="proj")):
        assert refused(answer) == "limit_reached" and data(answer)["ran_out"] == "time"
    more, _ = inbox_forms(home.owner)
    assert more["label"] == "Allow 24 more hours"


@pytest.mark.parametrize("fails", ["incr", "swap"])
def test_a_counter_that_does_not_answer_refuses(home: Home, monkeypatch, fails: str) -> None:
    home.set(reads="1")
    if fails == "swap":
        home.read()

    class Down:
        def __getattr__(self, name: str):
            if name in ("incr" if fails == "incr" else "hreplace",):
                raise ConnectionError
            return getattr(home.app.state.dashboard.store, name)

    monkeypatch.setattr(home.book, "store", Down())
    answer = home.read()
    assert refused(answer) == "limit_unavailable"
    assert "project notes" not in json.dumps(answer)


def test_a_limit_record_someone_deleted_or_wrote_refuses(home: Home, memstore) -> None:
    home.set(reads="1")
    key = f"sdm:{LIMITS_KEY}"
    raw = memstore.hget(key, home.name)
    unsigned = raw.split(".", 2)[2].replace('"reads":1', '"reads":999')
    for value in (raw.replace('"reads":1', '"reads":999'), unsigned, None):
        if value is None:
            memstore.hdel(key, home.name)
        else:
            assert value != raw
            memstore.hset(key, home.name, value)
        assert refused(home.read()) == "limit_unavailable"
        assert refused(home.call("list_folder", folder_id="proj")) == "limit_unavailable"
    assert "can use nothing" in home.owner.get("/connections").text
    # Removing it on the dashboard is the person's to do, and then it works.
    post(home.owner, "/limits/clear", subject=home.name)
    assert home.read()["isError"] is False


def test_an_assistant_cannot_use_the_dashboards_forms(home: Home) -> None:
    home.set(reads="1")
    home.read()
    home.read()
    limit = home.limit()
    fresh = client(home.app)
    for path in ("set", "more", "stop", "clear"):
        r = fresh.post(
            f"/limits/{path}",
            data={"subject": home.name, "period": limit.period, "reads": "999"},
            headers={"Authorization": f"Bearer {home.token}"},
        )
        assert r.status_code in (302, 303, 401, 403), path
    assert home.limit() == limit
    # Another person, signed in, names the owner's assistant.
    eve = client(home.app)
    login(eve, "eve-code")
    for path in ("set", "more", "stop", "clear"):
        post(eve, f"/limits/{path}", subject=home.name, period=limit.period, reads="999")
    assert home.limit() == limit and home.book.read_all(EVE) == {}


@pytest.mark.parametrize(
    "form",
    [
        {},
        {"reads": "0"},
        {"reads": "-1"},
        {"reads": "ten"},
        {"reads": "1.5"},
        {"reads": "9" * 9},
        {"reads": "5", "ends": "soon"},
        {"reads": "5", "at_limit": "maybe"},
    ],
)
def test_a_form_that_makes_no_sense_saves_nothing(home: Home, form: dict) -> None:
    home.set(**form)
    assert home.limit() is None and home.read()["isError"] is False


def test_disconnecting_forgets_the_limit(home: Home, memstore) -> None:
    home.set(reads="5")
    home.read()
    post(home.owner, "/oauth/grants/revoke", grant_id=home.grant)
    assert memstore.hgetall(f"sdm:{LIMITS_KEY}") == {}


def test_a_token_refresh_keeps_the_grant_marked(home: Home, memstore) -> None:
    home.set(reads="5")
    grant = home.app.state.dashboard.mcp_oauth._grant(home.grant)
    assert grant.limits_saved
    assert type(grant).from_json(grant.to_json()).limits_saved
    assert '"limits_saved":true' in memstore.hget(f"sdm:{GRANTS_KEY}", home.grant)


def test_no_limit_adds_no_store_call(home: Home, monkeypatch) -> None:
    calls: list[str] = []
    for name in ("charge", "look", "refund"):
        monkeypatch.setattr(limits_module.Limits, name, lambda *_a, **_k: calls.append("limits"))
    assert home.read()["isError"] is False
    assert calls == []


# ---- a person paired with ----------------------------------------------------------------


class Pair(Home):
    def __init__(self, app, world) -> None:
        super().__init__(app, world)
        self.eve = client(app)
        login(self.eve, "eve-code")
        _, token = connect(self.eve, GROK, "Grok Eve", role="editor")
        self.eve_token = token["access_token"]
        self.link = _pair(app, OWNER_EMAIL, EVE)
        post(self.owner, "/sharing/add", file_id="proj")
        self.name = f"peer:{EVE}"

    def shared(self, tool: str = "read_shared_file", **more) -> dict:
        arguments = {"owner": OWNER_EMAIL, **more}
        if tool == "read_shared_file":
            arguments.setdefault("file_id", "proj-notes")
        return call_tool(self.eve, self.eve_token, tool, **arguments)


@pytest.fixture
def pair(p2_app, world) -> Pair:
    return Pair(p2_app, world)


def test_a_paired_person_gets_so_much_and_the_owner_is_asked(pair: Pair) -> None:
    pair.set(reads="3")
    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(lambda _: pair.shared(), range(6)))
    assert sum(not r["isError"] for r in results) == 3
    bad = next(data(r) for r in results if r["isError"])
    assert bad["error"] == "limit_reached" and OWNER_EMAIL in bad["message"]
    # Browsing it on the dashboard counts on the same limit.
    page = pair.eve.get(f"/shared/open?owner={OWNER_EMAIL}&id=proj-notes")
    assert "project notes alpha" not in page.text
    [row] = pair.rows("limit_reached")
    assert row["person"] == EVE
    more, _ = inbox_forms(pair.owner)
    assert more["label"] == "Allow 3 more" and more["subject"] == f"peer:{EVE}"
    assert "used up" not in pair.eve.get("/inbox").text
    # Eve cannot allow it herself.
    post(pair.eve, "/limits/more", subject=more["subject"], period=more["period"])
    assert refused(pair.shared()) == "limit_reached"
    post(pair.owner, "/limits/more", subject=more["subject"], period=more["period"])
    assert pair.shared()["isError"] is False
    # Her own assistant's calls elsewhere, and the owner's, are not counted here.
    assert pair.read()["isError"] is False


def test_after_the_end_a_paired_person_sees_nothing(pair: Pair, monkeypatch) -> None:
    pair.set(ends="1h")
    assert pair.shared()["isError"] is False
    real = pair.book.clock
    monkeypatch.setattr(pair.book, "clock", lambda: real() + 3601)
    assert refused(pair.shared()) == "limit_reached"
    assert refused(pair.shared("list_shared_folder", folder_id="proj")) == "limit_reached"
    listed = call_tool(pair.eve, pair.eve_token, "list_shared_with_me")
    assert data(listed)["people"] == []


def test_a_paired_persons_missing_record_refuses(pair: Pair, memstore) -> None:
    pair.set(reads="3")
    memstore.hdel(f"sdm:{LIMITS_KEY}", pair.name)
    assert refused(pair.shared()) == "limit_unavailable"


def test_a_paired_persons_changes_are_counted_under_the_hourly_ceiling(pair: Pair) -> None:
    assert _set(pair.owner, "proj").status_code == 303
    pair.set(changes="2", reads="1")
    before = len(pair.world.files)
    make = {"title": "t", "content": "c", "parent_id": "proj"}
    for _ in range(2):
        assert pair.shared("create_shared_doc", **make)["isError"] is False
    # Outside what is shared: refused by the check, and not counted.
    pair.set(changes="3")
    assert pair.shared("create_shared_doc", **{**make, "parent_id": "priv"})["isError"] is True
    assert pair.used("changes") == 0
    for _ in range(3):
        assert pair.shared("create_shared_doc", **make)["isError"] is False
    assert refused(pair.shared("create_shared_doc", **make)) == "limit_reached"
    assert len(pair.world.files) == before + 5
    # A limit far above it does not lift the 30 an hour.
    pair.set(changes="1000")
    codes = [pair.shared("create_shared_doc", **make) for _ in range(30)]
    assert sum(not r["isError"] for r in codes) == 25
    assert refused(codes[-1]) == "rate_limited"
    assert pair.used("changes") == 25


def test_a_new_pairing_starts_without_the_old_limit(pair: Pair, memstore) -> None:
    pair.set(reads="1")
    pair.shared()
    pair.app.state.mailbox.revoke(OWNER_EMAIL, pair.link)
    assert memstore.hgetall(f"sdm:{LIMITS_KEY}") == {}
    _pair(pair.app, OWNER_EMAIL, EVE)
    post(pair.owner, "/sharing/add", file_id="proj")
    for _ in range(3):
        assert pair.shared()["isError"] is False


def test_messages_are_not_for_people(pair: Pair) -> None:
    pair.set(messages="5")
    assert pair.limit() is None


def test_deleting_the_person_removes_the_limit_on_them(pair: Pair, memstore) -> None:
    from botrbac_server.account_erase import erase_account

    pair.set(reads="1")
    assert memstore.hgetall(f"sdm:{LIMITS_KEY}") != {}
    erase_account(pair.app.state.dashboard, EVE)
    assert memstore.hgetall(f"sdm:{LIMITS_KEY}") == {}


def test_the_download_of_ones_own_data_has_the_limits(home: Home) -> None:
    home.set(reads="5")
    home.read()
    mine = home.owner.get("/settings/data.json").json()["limits"]
    assert mine[0]["limit"] == "5 reads, then ask me." and mine[0]["used"] == {"reads": 1}


def test_nothing_is_left_set_after_a_call(home: Home) -> None:
    home.set(reads="5")
    home.read()
    assert (current_principal.get(), current_guest.get()) == (None, None)
    assert limits_module._meters.get() == ()
    assert isinstance(home.app.state.dashboard.limits, limits_module.Limits)
    assert not isinstance(home.book.store, MemoryStore)
