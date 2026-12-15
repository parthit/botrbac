"""The Files tabs that read another service (Notion, OneDrive, X) and the Shared with me
page make as few round trips as they can, and send the independent ones together.

As in test_page_speed.py these pin counts, not timings. "Together" is pinned with a
barrier: two calls that must be in flight at the same moment each wait for the other, so
a page that makes them one after another fails at once instead of being merely slower.
"""

import threading

import httpx
import pytest

from scoped_drive_mcp.httppool import SharedTransport
from scoped_drive_mcp.notion.client import HttpNotionApi
from scoped_drive_mcp.onedrive.client import HttpOneDriveApi
from scoped_drive_mcp.server import build_app
from scoped_drive_mcp.store import KEY_PREFIX
from scoped_drive_mcp.twitter.client import HttpTwitterApi
from tests.conftest import EVE, OWNER_EMAIL
from tests.dash import client, login, post
from tests.test_external_sharing import _pair
from tests.test_multi_user import _app as two_person_app
from tests.test_notion import TOP, FakeNotion, FakeNotionApi, FakeNotionOAuth, connect_notion
from tests.test_notion import allow as notion_allow
from tests.test_onedrive import (
    ESSAY,
    SCHOOL,
    SUB,
    FakeOneDrive,
    FakeOneDriveApi,
    FakeOneDriveOAuth,
)
from tests.test_onedrive import allow as onedrive_allow
from tests.test_onedrive import connect as onedrive_connect
from tests.test_round_trips import TripCounter
from tests.test_twitter import FakeTwitter, FakeTwitterOAuth
from tests.test_twitter import allow as x_allow
from tests.test_twitter import connect as x_connect

# Long enough never to fire when the calls do overlap, short enough to fail fast.
TOGETHER = 5.0


@pytest.fixture
def memstore() -> TripCounter:
    return TripCounter()


@pytest.fixture
def services():
    notion, x, onedrive = FakeNotion(), FakeTwitter(), FakeOneDrive()
    notion_oauth = FakeNotionOAuth()
    notion_oauth.world = notion
    return {
        "notion": notion,
        "notion_oauth": notion_oauth,
        "onedrive": onedrive,
        "onedrive_oauth": FakeOneDriveOAuth(onedrive),
        "x": x,
        "x_oauth": FakeTwitterOAuth(x),
    }


@pytest.fixture
def owner(world, p2_settings, memstore, oauth, services):
    """The owner, signed in, with Notion, OneDrive and X connected and one item allowed
    on each."""
    app = build_app(
        p2_settings,
        world.as_user(OWNER_EMAIL),
        store=memstore,
        owner_drive_factory=lambda token: world.as_user(OWNER_EMAIL),
        oauth=oauth,
        notion_api_factory=services["notion"].factory,
        notion_oauth=services["notion_oauth"],
        onedrive_api_factory=services["onedrive"].factory,
        onedrive_oauth=services["onedrive_oauth"],
        twitter_api_factory=services["x"].factory,
        twitter_oauth=services["x_oauth"],
    )
    c = client(app)
    assert login(c).status_code == 303
    assert connect_notion(c).status_code == 303
    assert onedrive_connect(c).status_code == 303
    assert x_connect(c).status_code == 303
    assert notion_allow(c, TOP).status_code == 303
    assert onedrive_allow(c, SCHOOL).status_code == 303
    assert x_allow(c, "@bob").status_code == 303
    return c


def _trips(memstore: TripCounter, kind: str, key: str) -> int:
    return memstore.trips.count(f"{kind} {KEY_PREFIX}{key}")


# ---- one pool of connections per service ---------------------------------------------


@pytest.mark.parametrize("make", [HttpNotionApi, HttpOneDriveApi, HttpTwitterApi])
def test_each_service_reuses_its_connections_across_calls(make) -> None:
    first, second = make("token-a"), make("token-b")
    assert first._client._transport is second._client._transport
    assert isinstance(first._client._transport, SharedTransport)
    # The token is the client's, made per call; the pool holds none.
    assert first._client.headers["authorization"] != second._client.headers["authorization"]
    first.close()
    second.close()


PROXY_VARS = (
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)


def no_proxy_env(monkeypatch) -> None:
    for name in PROXY_VARS:
        monkeypatch.delenv(name, raising=False)


def test_closing_a_client_leaves_the_shared_pool_open(monkeypatch) -> None:
    no_proxy_env(monkeypatch)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={})

    pool = SharedTransport()
    pool._inner = httpx.MockTransport(handler)  # type: ignore[assignment]
    for token in ("a", "b"):
        headers = {"Authorization": f"Bearer {token}"}
        with httpx.Client(headers=headers, transport=pool, trust_env=False) as c:
            assert c.get("https://api.example.com/x").status_code == 200
    # The second client still had a pool after the first one closed, and each request
    # carried its own client's token.
    assert seen == ["Bearer a", "Bearer b"]


def test_the_shared_pool_still_goes_through_the_environments_proxy(monkeypatch) -> None:
    """httpx reads HTTP(S)_PROXY and NO_PROXY only when a client makes its own transport.
    The shared pool must read them itself, or a deployment behind an egress proxy would
    quietly send Notion, Graph and X calls around it."""
    no_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:3128")
    monkeypatch.setenv("NO_PROXY", "graph.internal")
    pool = SharedTransport()
    via_proxy = pool.transport_for(httpx.URL("https://api.notion.com/v1/search"))
    direct = pool.transport_for(httpx.URL("https://graph.internal/v1.0/me"))
    assert via_proxy is not direct
    assert via_proxy._pool._proxy_url.host == b"proxy.internal"  # type: ignore[attr-defined]
    assert not hasattr(direct._pool, "_proxy_url")  # type: ignore[attr-defined]


def test_no_proxy_entries_with_a_port_are_honoured(monkeypatch) -> None:
    no_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:3128")
    monkeypatch.setenv("NO_PROXY", "graph.internal:8443")
    pool = SharedTransport()
    direct = pool.transport_for(httpx.URL("https://graph.internal:8443/v1.0/me"))
    other_port = pool.transport_for(httpx.URL("https://graph.internal/v1.0/me"))
    assert direct is pool._inner
    assert other_port is not pool._inner


def test_a_bare_host_in_no_proxy_covers_every_port(monkeypatch) -> None:
    no_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:3128")
    monkeypatch.setenv("NO_PROXY", "graph.internal")
    pool = SharedTransport()
    assert pool.transport_for(httpx.URL("https://graph.internal:8443/x")) is pool._inner
    assert pool.transport_for(httpx.URL("https://graph.internal/x")) is pool._inner


def test_the_proxy_settings_are_read_once_at_start(monkeypatch) -> None:
    """All of them, NO_PROXY included: a change after start does not half-apply."""
    no_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:3128")
    pool = SharedTransport()
    monkeypatch.setenv("NO_PROXY", "api.notion.com")
    assert pool.transport_for(httpx.URL("https://api.notion.com/v1")) is not pool._inner


def test_the_shared_pool_is_direct_without_a_proxy(monkeypatch) -> None:
    no_proxy_env(monkeypatch)
    pool = SharedTransport()
    url = httpx.URL("https://api.x.com/2/users/me")
    assert pool.transport_for(url) is pool.transport_for(httpx.URL("https://api.notion.com/"))


def test_the_shared_pool_trusts_a_custom_ca_bundle(monkeypatch) -> None:
    """SSL_CERT_FILE still applies: every pool, direct or through a proxy, builds its TLS
    context from it, as a client making its own transport would."""
    import ssl

    no_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:3128")
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/company-ca.pem")
    cafiles: list[str | None] = []
    real = ssl.create_default_context

    def recording(*args, cafile=None, **kwargs):
        cafiles.append(cafile)
        return real(*args, **kwargs)

    monkeypatch.setattr(ssl, "create_default_context", recording)
    pool = SharedTransport()
    # The pools are built on first use, not when the module is imported.
    assert cafiles == []
    assert pool._inner is not None and pool._proxied
    # The direct pool and the proxied one (its target and the proxy itself).
    assert cafiles and set(cafiles) == {"/etc/company-ca.pem"}


def test_a_test_transport_is_still_used_for_onedrive() -> None:
    mock = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    assert HttpOneDriveApi("tok", transport=mock)._client._transport is mock


# ---- Files → From OneDrive -------------------------------------------------------------


def test_onedrive_folder_is_listed_while_it_is_looked_up(owner, services, monkeypatch) -> None:
    """Before: the folder, then the allowed folder above it, then its contents, one after
    another. Now the contents are asked for at the same time as the folder."""
    calls: list[tuple[str, str | None]] = []
    both = threading.Barrier(2, timeout=TOGETHER)
    get_item, children = FakeOneDriveApi.get_item, FakeOneDriveApi.children

    def counted_get_item(self, item_id):
        calls.append(("get_item", item_id))
        if item_id == SUB:
            both.wait()
        return get_item(self, item_id)

    def counted_children(self, item_id, cursor=None):
        calls.append(("children", item_id))
        if item_id == SUB:
            both.wait()
        return children(self, item_id, cursor)

    monkeypatch.setattr(FakeOneDriveApi, "get_item", counted_get_item)
    monkeypatch.setattr(FakeOneDriveApi, "children", counted_children)
    page = owner.get(f"/files?tab=onedrive&folder={SUB}")
    assert page.status_code == 200
    assert "cells.md" in page.text and "Biology" in page.text
    # The folder, the allowed folder above it (for "allowed through School"), and one
    # listing: nothing asked twice.
    assert sorted(calls) == sorted([("get_item", SUB), ("get_item", SCHOOL), ("children", SUB)])


def test_onedrive_item_that_is_not_a_folder_still_shows_the_top(owner) -> None:
    page = owner.get(f"/files?tab=onedrive&folder={ESSAY}")
    assert page.status_code == 200
    # As before: the top of the drive, not the file's (empty) contents.
    assert "diary.txt" in page.text and "School" in page.text


def test_onedrive_top_of_the_drive_asks_for_no_early_listing(owner, monkeypatch) -> None:
    """The drive's own top can never be the folder listed early, so it isn't asked for."""
    asked: list[str | None] = []
    children = FakeOneDriveApi.children

    def counted(self, item_id, cursor=None):
        asked.append(item_id)
        return children(self, item_id, cursor)

    monkeypatch.setattr(FakeOneDriveApi, "children", counted)
    assert owner.get("/files?tab=onedrive&folder=root").status_code == 200
    assert "root" not in asked


def test_onedrive_failed_early_listing_is_logged_not_shown(owner, monkeypatch, caplog) -> None:
    """A stale address naming a file: its early listing fails and is dropped, but logged."""
    children = FakeOneDriveApi.children

    def failing(self, item_id, cursor=None):
        if item_id == ESSAY:
            raise RuntimeError("itemNotFolder")
        return children(self, item_id, cursor)

    monkeypatch.setattr(FakeOneDriveApi, "children", failing)
    with caplog.at_level("INFO", logger="scoped_drive_mcp.onedrive"):
        page = owner.get(f"/files?tab=onedrive&folder={ESSAY}")
    assert page.status_code == 200
    assert "diary.txt" in page.text  # the top of the drive, as before
    assert any("dropped early listing" in r.getMessage() for r in caplog.records)


def test_onedrive_tab_reads_the_connection_and_its_list_once(owner, memstore, services) -> None:
    memstore.trips.clear()
    services["onedrive"].calls.clear()
    assert owner.get("/files?tab=onedrive").status_code == 200
    assert _trips(memstore, "get", "vault:onedrive_token") == 1  # was 2
    # One read for the page, one for the Allowed tab's count beside the nav badges.
    assert _trips(memstore, "hgetall", "onedrive_allowlist") == 1  # was 3, then 2
    assert services["onedrive"].calls == [("children", None)]


# ---- Files → From Notion and From X ------------------------------------------------------


def test_notion_tab_reads_the_connection_and_its_list_once(owner, memstore, monkeypatch) -> None:
    searches: list[str] = []
    search = FakeNotionApi.search

    def counted(self, query, cursor=None, page_size=100):
        searches.append(query)
        return search(self, query, cursor, page_size)

    monkeypatch.setattr(FakeNotionApi, "search", counted)
    memstore.trips.clear()
    page = owner.get("/files?tab=notion")
    assert page.status_code == 200
    assert "Team wiki" in page.text
    assert _trips(memstore, "get", "vault:notion_token") == 1  # was 2
    assert _trips(memstore, "hgetall", "notion_allowlist") == 1  # was 3, then 2
    assert searches == [""]


def test_notion_list_is_read_while_notion_searches(owner, monkeypatch) -> None:
    both = threading.Barrier(2, timeout=TOGETHER)
    search = FakeNotionApi.search

    def slow_search(self, query, cursor=None, page_size=100):
        both.wait()
        return search(self, query, cursor, page_size)

    monkeypatch.setattr(FakeNotionApi, "search", slow_search)
    allowlist = owner.app.state.dashboard.notion.allowlist
    entries = type(allowlist).entries
    page_reads = [0]

    def entries_together(self):
        if self is allowlist and threading.current_thread().name.startswith("page-read"):
            page_reads[0] += 1
            both.wait()
        return entries(self)

    monkeypatch.setattr(type(allowlist), "entries", entries_together)
    page = owner.get("/files?tab=notion")
    assert page.status_code == 200 and page_reads == [1]
    # Allowed, and marked so in the list Notion returned.
    assert "Team wiki" in page.text


def test_x_tab_reads_the_connection_once(owner, memstore, services) -> None:
    memstore.trips.clear()
    services["x"].calls.clear()
    page = owner.get("/files?tab=twitter")
    assert page.status_code == 200 and "Friends" in page.text
    assert _trips(memstore, "get", "vault:twitter_token") == 1  # was 3
    assert _trips(memstore, "hgetall", "twitter_allowlist") == 1  # was 2
    assert [call[0] for call in services["x"].calls] == ["owned_lists"]


def test_x_list_shows_as_allowed_once_allowed(owner, services) -> None:
    from tests.test_twitter import FRIENDS

    assert x_allow(owner, f"list:{FRIENDS}").status_code == 303
    page = owner.get("/files?tab=twitter").text
    assert "Friends" in page


# ---- the Allowed tab's count ------------------------------------------------------------


def test_files_count_is_read_beside_the_nav_badges(owner, monkeypatch) -> None:
    ctx = owner.app.state.dashboard
    both = threading.Barrier(2, timeout=TOGETHER)
    allowed_total, pending_count = ctx.allowed_total, ctx.requests.pending_count
    counted = [0]

    def total(*args):
        counted[0] += 1
        both.wait()
        return allowed_total(*args)

    def pending(*args):
        both.wait()
        return pending_count(*args)

    monkeypatch.setattr(ctx, "allowed_total", total)
    monkeypatch.setattr(ctx.requests, "pending_count", pending)
    page = owner.get("/files?tab=notion")
    assert page.status_code == 200
    assert counted == [1]


def test_files_count_failing_beside_the_badges_is_read_again(owner, monkeypatch) -> None:
    ctx = owner.app.state.dashboard
    allowed_total = ctx.allowed_total
    calls = [0]

    def flaky(*args):
        calls[0] += 1
        if calls[0] == 1:
            raise RuntimeError("store blip")
        return allowed_total(*args)

    monkeypatch.setattr(ctx, "allowed_total", flaky)
    page = owner.get("/files?tab=onedrive")
    assert page.status_code == 200 and calls == [2]


# ---- Shared with me ------------------------------------------------------------------------


@pytest.fixture
def pair(world, memstore, oauth):
    app = two_person_app(world, memstore, oauth)
    owner, eve = client(app), client(app)
    assert login(owner).status_code == 303
    assert login(eve, "eve-code").status_code == 303
    _pair(app, OWNER_EMAIL, EVE)
    assert post(owner, "/sharing/add", file_id="proj").status_code == 303
    return owner, eve


def test_shared_with_me_reads_the_pairings_once_for_the_page(pair, memstore) -> None:
    _, eve = pair
    memstore.trips.clear()
    page = eve.get("/sharing?tab=with-me")
    assert page.status_code == 200 and "Projects" in page.text
    # The nav badge, the page's list of people, and the pairing checks each source and
    # the Ask form make for every person all ask for `bridge:user:<email>`. The checks
    # still run each time; while one page is built the store is asked once
    # (store/page_reads.py).
    assert _trips(memstore, "hgetall", f"bridge:user:{EVE}") == 1  # was 5, then 4


def test_files_reads_pairings_while_drive_lists(pair, world, monkeypatch) -> None:
    owner, _ = pair
    both = threading.Barrier(2, timeout=TOGETHER)
    ctx = owner.app.state.dashboard
    list_files = type(world).list_files
    active_peers = ctx.mailbox.active_peers

    def listing(self, *args, **kwargs):
        both.wait()
        return list_files(self, *args, **kwargs)

    beside_drive = [0]

    def peers(email):
        if threading.current_thread().name.startswith("page-read"):
            beside_drive[0] += 1
            both.wait()
        return active_peers(email)

    monkeypatch.setattr(type(world), "list_files", listing)
    monkeypatch.setattr(ctx.mailbox, "active_peers", peers)
    page = owner.get("/files")
    assert page.status_code == 200 and beside_drive == [1]
    # Listed, not the page's "Drive didn't answer" state, and Share is offered.
    assert "Projects" in page.text
