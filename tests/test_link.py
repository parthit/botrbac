"""Link: an assistant asks to buy one thing, its owner approves it in Link, and the card
goes to that assistant, once. Most of these tests are ways to get a card, or to spend, that
must not work."""

import json
import threading
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from pydantic import ValidationError

from botrbac_server.auth import Principal, current_principal
from botrbac_server.config import Role
from botrbac_server.humanize import describe
from botrbac_server.link import client as link_client
from botrbac_server.link import service as link_module
from botrbac_server.link.client import (
    HttpLinkApi,
    LinkApiError,
    LinkOAuth,
    LinkOAuthError,
    LinkOAuthUnavailableError,
    LinkRateLimitedError,
    LinkRefusedError,
    LinkTokens,
    LinkUnauthorizedError,
    link_page,
    scopes_acceptable,
)
from botrbac_server.link.service import (
    LinkSettings,
    LinkSettingsError,
    parse_amount,
    settings_from_form,
    shop_host,
)
from botrbac_server.policy import (
    ADMIN_TOOLS,
    AGENT_ROLE_TOOLS,
    FEATURE_DEFAULTS,
    LINK_TOOLS,
    VIEWER_TOOLS,
    PayloadToolError,
    has_permission,
)
from botrbac_server.server import build_app
from botrbac_server.store import LINK_TOKEN_KEY, MemoryStore
from tests.conftest import BASE_URL, EVE, OWNER_EMAIL, TOKENS, make_settings
from tests.conftest import FakeOAuth as GoogleOAuth
from tests.dash import MCP_HEADERS, client, csrf, login
from tests.test_mcp_oauth import CLAUDE, GROK, call_tool, connect, tool_names
from tests.test_multi_user import as_actor

NUMBER = "4242424242424242"
CVC = "987"
AGENTIC = "payment_methods.agentic"
SETTINGS = {
    "link_oauth_client_id": "lwlpk_test_client",
    "link_oauth_client_secret": "lwlsk_test_secret",
    "link_publishable_key": "pk_live_123",
}
BUY = {
    "shop_name": "Paper Shop",
    "shop_url": "https://www.paper.example/checkout?cart=9",
    "amount": "24.99",
    "currency": "usd",
    "what": "Printer paper, the box you asked me to reorder",
}


class FakeLink:
    """Link's side: spend requests, and which access tokens it takes."""

    def __init__(self) -> None:
        self.tokens = {"access-1"}
        self.requests: dict[str, dict] = {}
        self.by_key: dict[str, str] = {}
        self.calls: list[tuple] = []
        self.bodies: list[dict] = []
        self.change: dict = {}  # what Link answers instead of what was asked
        self.fail: dict[str, Exception] = {}
        self.during: dict = {}  # something that happens while a call is under way
        self.issues = False  # reading a card moves the purchase to "submitted"
        self.lock = threading.Lock()

    def approve(self, request_id: str | None = None) -> None:
        for key, data in self.requests.items():
            if request_id in (None, key) and data["status"] == "pending_approval":
                data["status"] = "approved"

    def factory(self, token: str) -> "FakeLinkApi":
        return FakeLinkApi(self, token)


class FakeLinkApi:
    def __init__(self, world: FakeLink, token: str) -> None:
        self.world, self.token = world, token

    def _begin(self, name: str, *about) -> None:
        if self.token not in self.world.tokens:
            raise LinkUnauthorizedError(401)
        with self.world.lock:
            self.world.calls.append((name, *about))
        if name in self.world.during:
            self.world.during.pop(name)()
        if name in self.world.fail:
            raise self.world.fail[name]

    def create(self, body: dict) -> dict:
        self.world.bodies.append(body)
        self._begin("create", body["amount"])
        key = body["idempotency_key"]
        if key not in self.world.by_key:
            made = f"spr_{len(self.world.requests) + 1}"
            self.world.by_key[key] = made
            kept = ("amount", "currency", "merchant_name", "merchant_url", "credential_type")
            self.world.requests[made] = {
                "id": made,
                "status": "created",
                "buffer_amount": body.get("buffer_amount"),
                **{k: body[k] for k in kept},
            }
        return self._view(self.world.by_key[key])

    def _view(self, request_id: str, card: bool = False) -> dict:
        if request_id not in self.world.requests:
            raise LinkRefusedError(404, "not_found")
        out = {**self.world.requests[request_id], **self.world.change}
        if out["status"] == "pending_approval":
            out["approval_url"] = (
                self.world.change.get("approval_url")
                or f"https://app.link.com/approve/{request_id}"
            )
        if card and out["status"] in ("approved", "submitted"):
            if self.world.issues:
                out["status"] = self.world.requests[request_id]["status"] = "submitted"
            out["card"] = {
                "id": "card_1", "brand": "visa", "number": NUMBER, "cvc": CVC,
                "exp_month": 12, "exp_year": 2030, "valid_until": "2030-01-01",
                "billing_address": {"name": "A Person", "line1": "1 Road", "x": "extra"},
            }  # fmt: skip
        return out

    def request(self, request_id: str, card: bool = False) -> dict:
        self._begin("card" if card else "read", request_id)
        return self._view(request_id, card)

    def ask_approval(self, request_id: str) -> dict:
        self._begin("approval", request_id)
        self.world.requests[request_id]["status"] = "pending_approval"
        return {
            "id": request_id,
            "approval_link": f"https://app.link.com/approve/{request_id}?token=s3cret-approval",
        }

    def cancel(self, request_id: str) -> dict:
        self._begin("cancel", request_id)
        # What Link's documentation lists. Not a card it has set up ("submitted").
        if self.world.requests[request_id]["status"] not in (
            "created", "pending_approval", "approved",
        ):  # fmt: skip
            raise LinkRefusedError(409)
        self.world.requests[request_id]["status"] = "canceled"
        return self._view(request_id)


class FakeOAuth(LinkOAuth):
    def __init__(self, world: FakeLink) -> None:
        super().__init__(
            "lwlpk_test_client", "lwlsk_test_secret", "pk_live_123",
            "https://drive.example.com/connect/link/callback",
        )  # fmt: skip
        self.world = world
        self.grant = AGENTIC
        self.extra = False
        self.refreshed: list[str] = []
        self.revoked: list[str] = []
        self.confirm = True

    def exchange_code(self, code: str, verifier: str) -> LinkTokens:
        assert code == "link-code" and len(verifier) >= 43
        return LinkTokens(
            "access-1", "refresh-1", time.time() + 3000, set(self.grant.split()), self.extra
        )

    def refresh(self, refresh_token: str) -> LinkTokens:
        # Like Link: a refresh token works once.
        if refresh_token in self.refreshed:
            raise LinkOAuthError("Link refused the connection")
        self.refreshed.append(refresh_token)
        n = len(self.refreshed) + 1
        self.world.tokens = {f"access-{n}"}
        return LinkTokens(f"access-{n}", f"refresh-{n}", time.time() + 3000, {AGENTIC}, self.extra)

    def revoke(self, refresh_token: str) -> bool:
        self.revoked.append(refresh_token)
        return self.confirm


@pytest.fixture
def world_link() -> FakeLink:
    return FakeLink()


@pytest.fixture
def oauth(world_link) -> FakeOAuth:
    return FakeOAuth(world_link)


def make_app(world, memstore, world_link, oauth, **overrides):
    return build_app(
        make_settings(root_folder_id=None, **{**SETTINGS, **overrides}),
        world.as_user(OWNER_EMAIL),
        store=memstore,
        owner_drive_factory=lambda _t: world.as_user(OWNER_EMAIL),
        oauth=GoogleOAuth(),
        link_api_factory=world_link.factory,
        link_oauth=oauth,
    )


@pytest.fixture
def app(world, memstore, world_link, oauth):
    return make_app(world, memstore, world_link, oauth)


@pytest.fixture
def c(app):
    c = client(app)
    assert login(c).status_code == 303
    return c


def start_link(c) -> dict[str, str]:
    r = c.post("/connect/link", data={"csrf": csrf(c, "/connections")})
    assert r.status_code == 303, r.text
    assert r.headers["location"].startswith("https://login.link.com/auth?")
    return {k: v[0] for k, v in parse_qs(urlparse(r.headers["location"]).query).items()}


def connect_link(c):
    return c.get(
        "/connect/link/callback", params={"code": "link-code", "state": start_link(c)["state"]}
    )


def bot(c, name: str = "Grok", role: str = "editor", link: str = "on", redirect: str = GROK) -> str:
    _, granted = connect(
        c, redirect, name=name, role=role, features_shown="link", feature_link=link
    )
    return granted["access_token"]


@pytest.fixture
def ready(c):
    """(client, the assistant's token), with Link connected and switched on for it."""
    r = connect_link(c)
    assert r.status_code == 303 and r.headers["location"] == "/link", r.text
    return c, bot(c)


def ok(result: dict) -> dict:
    assert not result.get("isError"), result
    return result["structuredContent"]


def refused(result: dict) -> dict:
    assert result.get("isError"), result
    return result["structuredContent"]


def buy(c, token, **changes) -> dict:
    return call_tool(c, token, "link_request_purchase", **{**BUY, **changes})


def card(c, token, purchase_id: str) -> dict:
    return call_tool(c, token, "link_get_card", purchase_id=purchase_id)


def approved(c, token, world_link, **changes) -> str:
    said = ok(buy(c, token, **changes))
    world_link.approve()
    return said["purchase_id"]


def service(c):
    return c.app.state.dashboard.link


def move_clock(c, seconds: float) -> None:
    service(c).clock = lambda: time.time() + seconds


def set_limits(c, **changes):
    form = {"currency": "USD", "most_each": "50", "most_day": "100", "count_day": "3", "shops": ""}
    return c.post("/link/limits", data={"csrf": csrf(c, "/link"), **form, **changes})


# ---- the whole way ------------------------------------------------------------------------


def test_ask_approve_and_pay_once(ready, world_link, memstore, capsys) -> None:
    c, token = ready
    said = ok(buy(c, token))
    assert said["status"] == "pending_approval" and said["amount"] == "24.99 USD"
    assert said["test"] is True  # no LINK_LIVE: no real money
    assert said["approve_at"] == f"{BASE_URL}/link"
    asked = world_link.bodies[0]
    assert asked["amount"] == 2499 and asked["buffer_amount"] == 0 and asked["test"] is True
    assert asked["request_approval"] is False and asked["credential_type"] == "card"
    assert asked["merchant_url"] == "https://www.paper.example/"
    assert len(asked["context"]) >= 100 and "Grok" in asked["context"]
    assert not {"recurring", "delegated", "approval_policy"} & set(asked)

    early = refused(card(c, token, said["purchase_id"]))
    assert early["error"] == "link_not_approved" and "card" not in [n for n, *_ in world_link.calls]

    world_link.approve()
    checked = ok(call_tool(c, token, "link_check_purchase", purchase_id=said["purchase_id"]))
    assert checked["status"] == "approved" and NUMBER not in json.dumps(checked)
    paid = ok(card(c, token, said["purchase_id"]))
    assert paid["card"]["number"] == NUMBER and paid["card"]["cvc"] == CVC
    assert paid["card"]["billing_address"] == {"name": "A Person", "line1": "1 Road"}
    assert paid["pay_only"]["amount"] == "24.99 USD"

    again = refused(card(c, token, said["purchase_id"]))
    assert again["error"] == "link_card_given"
    assert [n for n, *_ in world_link.calls].count("card") == 1

    # The card and Link's approval address are nowhere: not stored, logged or on a page.
    everything = dump(memstore) + capsys.readouterr().out + c.get("/link").text
    everything += c.get("/activity").text
    for secret in (NUMBER, "A Person", "s3cret-approval", "access-1", "refresh-1"):
        assert secret not in everything
    activity = c.get("/activity").text
    assert "got the one-time card for 24.99 USD at “Paper Shop”" in activity


def dump(memstore: MemoryStore) -> str:
    return json.dumps(
        {k: v for k, v in vars(memstore).items() if isinstance(v, dict | list | set)}, default=str
    )


def test_the_assistant_never_gets_links_approval_address(ready, world_link) -> None:
    c, token = ready
    said = buy(c, token)
    purchase = said["structuredContent"]["purchase_id"]
    world_link.requests["spr_1"]["status"] = "requires_action"
    world_link.change = {
        "status_details": {
            "requires_action": {
                "next_action": {
                    "action_url": "https://app.link.com/verify/abc",
                    "display_message": "Confirm your identity",
                }
            }
        }
    }
    more = call_tool(c, token, "link_check_purchase", purchase_id=purchase)
    listed = call_tool(c, token, "link_overview")
    for answer in (said, more, listed):
        assert "link.com" not in json.dumps(answer)
    page = c.get("/link").text
    assert "Confirm your identity" in page and "app.link.com/verify" not in page


def test_only_the_signed_in_owner_opens_links_page(ready, world_link) -> None:
    c, token = ready
    purchase = ok(buy(c, token))["purchase_id"]
    form = {"purchase": purchase}
    assert c.post("/link/approve", data=form).status_code in (400, 403)  # no csrf
    r = c.post("/link/approve", data={**form, "csrf": csrf(c, "/link")})
    assert r.status_code == 303
    assert r.headers["location"].startswith("https://app.link.com/approve/spr_1")
    fresh = client(c.app)
    for path in ("/link", "/connect/link/callback"):
        assert fresh.get(path).headers["location"].startswith("/login")
    bearer = {"Authorization": f"Bearer {token}"}
    assert fresh.post("/link/approve", data=form, headers=bearer).status_code in (303, 401, 403)
    assert "link.com" not in fresh.get("/link", headers=bearer).text


@pytest.mark.parametrize(
    "bad",
    [
        "https://link.com.evil.example/a", "https://evil.example/link.com", "http://app.link.com/a",
        "https://a@app.link.com/", "https://app.link.com:8443/", "https://xlink.com/",
        "javascript:alert(1)", "https://app.link.com\\@evil.example/", "https://app.link.com/\n",
        None, 7,
    ],
)  # fmt: skip
def test_an_approval_address_off_link_is_never_opened(bad) -> None:
    assert link_page(bad) is None


def test_a_strange_approval_address_from_link_is_not_followed(ready, world_link) -> None:
    c, token = ready
    world_link.change = {"approval_url": "https://evil.example/a"}
    original = FakeLinkApi.ask_approval

    def elsewhere(self, request_id):
        original(self, request_id)
        return {"id": request_id, "approval_link": "https://evil.example/approve"}

    FakeLinkApi.ask_approval = elsewhere
    try:
        purchase = ok(buy(c, token))["purchase_id"]
    finally:
        FakeLinkApi.ask_approval = original
    r = c.post("/link/approve", data={"purchase": purchase, "csrf": csrf(c, "/link")})
    assert r.headers["location"].startswith("/link")


# ---- who may ----------------------------------------------------------------------------


def test_link_is_off_until_its_owner_turns_it_on_for_an_app_that_may_edit(c) -> None:
    connect_link(c)
    assert FEATURE_DEFAULTS["link"] is False
    for name, role, switch in (("A", "editor", "off"), ("B", "viewer", "on")):
        token = bot(c, name, role, switch, CLAUDE)
        assert not tool_names(c, token) & LINK_TOOLS
        assert call_tool(c, token, "link_request_purchase", **BUY).get("isError")
        assert call_tool(c, token, "link_get_card", purchase_id="buy_x").get("isError")
    assert tool_names(c, bot(c)) >= LINK_TOOLS


def test_api_tokens_roles_and_shared_connections_can_never_buy(ready, world_link) -> None:
    c, _ = ready
    assert not LINK_TOOLS & VIEWER_TOOLS and LINK_TOOLS <= ADMIN_TOOLS
    assert not LINK_TOOLS & AGENT_ROLE_TOOLS
    for role in TOKENS:
        for tool in LINK_TOOLS:
            assert not has_permission(Principal(token_name="t", role=Role(role)), tool)
        body = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "link_request_purchase", "arguments": BUY},
        }  # fmt: skip
        headers = {**MCP_HEADERS, "Authorization": f"Bearer {TOKENS[role]}"}
        assert c.post("/mcp", json=body, headers=headers).json()["result"]["isError"]
    shared = Principal(token_name="x", role=Role.ADMIN, grant_id="g1", workload="agent-7")
    for who in (None, shared, Principal(token_name="t", role=Role.ADMIN)):
        with as_actor(OWNER_EMAIL), pytest.raises(PayloadToolError):
            service(c).overview(who)
    assert world_link.calls == []


def test_another_assistant_cannot_see_take_or_cancel_a_purchase(ready, world_link) -> None:
    c, token = ready
    purchase = approved(c, token, world_link)
    other = bot(c, "Other", redirect=CLAUDE)
    assert ok(call_tool(c, other, "link_overview"))["your_purchases"] == []
    world_link.calls.clear()
    for tool in ("link_check_purchase", "link_get_card", "link_cancel_purchase"):
        said = refused(call_tool(c, other, tool, purchase_id=purchase))
        assert said["error"] == "link_purchase_not_found"
        gone = refused(call_tool(c, other, tool, purchase_id="buy_" + "x" * 24))
        assert gone == said  # reads like one that does not exist
    assert world_link.calls == []
    assert ok(card(c, token, purchase))["card"]["number"] == NUMBER


def test_hours_close_it(ready, world_link, monkeypatch) -> None:
    from botrbac_server.mcp_oauth import GRANTS_KEY, _hours_key

    c, token = ready
    purchase = approved(c, token, world_link)
    oauth = c.app.state.dashboard.mcp_oauth
    grant = next(iter(oauth.store.hgetall(GRANTS_KEY)))
    hour = (time.gmtime().tm_hour + 6) % 24
    oauth.store.set(
        _hours_key(grant),
        json.dumps([{"id": "w1", "what": "link", "start": f"{hour:02}:00",
                     "end": f"{hour:02}:05", "tz": "UTC"}]),
    )  # fmt: skip
    assert refused(card(c, token, purchase))["error"] == "outside_hours"
    assert refused(buy(c, token))["error"] == "outside_hours"
    assert oauth.may_still(grant, "link_get_card") is False


# ---- limits -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"amount": "50.01"}, "link_over_limit"),
        ({"currency": "eur"}, "link_over_limit"),
        ({"amount": "0"}, "invalid_input"),
        ({"amount": "-5"}, "invalid_input"),
        ({"amount": "1e1"}, "invalid_input"),
        ({"amount": "24.999"}, "invalid_input"),
        ({"amount": "24,99"}, "invalid_input"),
        ({"amount": "٢٤"}, "invalid_input"),
        ({"amount": ""}, "invalid_input"),
        ({"shop_url": "http://paper.example"}, "invalid_input"),
        ({"shop_url": "https://paper.example@evil.example"}, "invalid_input"),
        ({"shop_url": "https://10.0.0.1/"}, "invalid_input"),
        ({"shop_url": "https://xn--pypal-4ve.com/"}, "invalid_input"),
        ({"shop_url": "https://pаypal.com/"}, "invalid_input"),
        ({"shop_url": "https://localhost/"}, "invalid_input"),
        ({"shop_name": "\u202e\u200b"}, "invalid_input"),
        ({"what": "stuff"}, "invalid_input"),
    ],
)
def test_what_does_not_fit_never_reaches_link(ready, world_link, changes, error) -> None:
    c, token = ready
    assert refused(buy(c, token, **changes))["error"] == error
    assert world_link.calls == [] and service_rows(c) == []


def service_rows(c) -> list:
    with as_actor(OWNER_EMAIL):
        return service(c).purchases()


def test_the_day_has_a_total_and_a_number(ready, world_link) -> None:
    c, token = ready
    ok(buy(c, token, amount="50"))
    ok(buy(c, token, amount="40"))
    said = refused(buy(c, token, amount="10.01"))
    assert said["error"] == "link_daily_limit" and "10.00 USD is left" in said["message"]
    ok(buy(c, token, amount="10.00"))
    assert refused(buy(c, token, amount="0.50"))["error"] == "link_daily_limit"
    # Another assistant shares the same limits, and so does cancelling and asking again.
    other = bot(c, "Other", redirect=CLAUDE)
    assert refused(buy(c, other, amount="1"))["error"] == "link_daily_limit"
    first = service_rows(c)[-1].id
    ok(call_tool(c, token, "link_cancel_purchase", purchase_id=first))
    assert refused(buy(c, token, amount="1"))["error"] == "link_daily_limit"
    move_clock(c, 24 * 3600 + 60)
    ok(buy(c, token, amount="1", shop_name="Tomorrow"))


def test_a_card_that_left_counts_even_after_a_cancel(ready, world_link) -> None:
    c, token = ready
    set_limits(c, count_day="10", most_day="60")
    purchase = approved(c, token, world_link, amount="50")
    ok(card(c, token, purchase))
    ok(call_tool(c, token, "link_cancel_purchase", purchase_id=purchase))
    assert refused(buy(c, token, amount="20"))["error"] == "link_daily_limit"


def test_another_currency_does_not_start_the_day_again(ready, world_link) -> None:
    c, token = ready
    set_limits(c, count_day="10")
    purchase = approved(c, token, world_link, amount="50")
    ok(card(c, token, purchase))
    ok(buy(c, token, amount="50"))
    set_limits(c, count_day="10", currency="EUR")
    assert "Buying in EUR starts 24 hours after the last USD purchase." in c.get("/link").text
    said = refused(buy(c, token, amount="1", currency="eur"))
    assert said["error"] == "link_daily_limit" and "USD" in said["message"]
    assert ok(call_tool(c, token, "link_overview"))["left_in_24_hours"] == "0.00 EUR"
    # Back to the old one: what was spent is still spent.
    set_limits(c, count_day="10")
    assert refused(buy(c, token, amount="1"))["error"] == "link_daily_limit"
    set_limits(c, count_day="10", currency="EUR")
    move_clock(c, 24 * 3600 + 60)
    ok(buy(c, token, amount="1", currency="eur"))


def test_a_purchase_that_cost_nothing_does_not_hold_up_another_currency(ready) -> None:
    c, token = ready
    said = ok(buy(c, token))
    ok(call_tool(c, token, "link_cancel_purchase", purchase_id=said["purchase_id"]))
    set_limits(c, currency="EUR")
    assert "Buying in EUR" not in c.get("/link").text
    ok(buy(c, token, currency="eur"))


def test_many_at_once_never_pass_the_limit(ready, world_link) -> None:
    c, _ = ready
    svc = service(c)
    grant = next(iter(c.app.state.dashboard.mcp_oauth.store.hgetall("oauth:grants")))
    who = Principal(token_name="x", role=Role.EDITOR, grant_id=grant, client_name="Grok")
    done: list[str] = []
    start = threading.Barrier(8)

    def ask(n: int) -> None:
        with as_actor(OWNER_EMAIL):
            start.wait()
            try:
                svc.ask(who, f"Shop {n}", f"https://shop{n}.example", "40", "usd", BUY["what"])
                done.append("asked")
            except PayloadToolError:
                done.append("refused")

    threads = [threading.Thread(target=ask, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(done) == 8 and sum(r["amount"] for r in world_link.requests.values()) <= 10_000


def test_asking_twice_does_not_buy_twice(ready, world_link) -> None:
    c, token = ready
    first, second = ok(buy(c, token)), ok(buy(c, token))
    assert first["purchase_id"] == second["purchase_id"] and len(world_link.requests) == 1


def test_only_the_shops_named(ready, world_link) -> None:
    c, token = ready
    assert set_limits(c, shops="paper.example\nhttps://www.other.example/shop").status_code == 303
    ok(buy(c, token))
    for url in (
        "https://evil.example",
        "https://notpaper.example",
        "https://paper.example.evil.co",
    ):
        assert refused(buy(c, token, shop_url=url))["error"] == "link_shop_not_allowed"
    assert ok(call_tool(c, token, "link_overview"))["shops"] == ["paper.example", "other.example"]


def test_a_limit_lowered_after_approval_still_holds_the_card(ready, world_link) -> None:
    c, token = ready
    purchase = approved(c, token, world_link)
    set_limits(c, most_each="10")
    assert refused(card(c, token, purchase))["error"] == "link_over_limit"
    set_limits(c, shops="other.example")
    assert refused(card(c, token, purchase))["error"] == "link_shop_not_allowed"
    assert not [n for n, *_ in world_link.calls if n == "card"]


@pytest.mark.parametrize(
    "form",
    [
        {"most_each": "500.01"}, {"most_each": "60", "most_day": "50"}, {"count_day": "0"},
        {"count_day": "11"}, {"currency": "BTC"}, {"most_day": "5001"}, {"most_each": "x"},
        {"shops": "10.0.0.1"}, {"most_each": "NaN"},
    ],
)  # fmt: skip
def test_limits_that_make_no_sense_are_not_saved(ready, form) -> None:
    c, _ = ready
    assert set_limits(c, **form).status_code in (303, 400)
    with as_actor(OWNER_EMAIL):
        assert service(c).settings() == LinkSettings()


def test_yen_has_no_cents() -> None:
    assert parse_amount("1200", "jpy") == 1200 and parse_amount("12.50", "jpy") is None
    form = {"currency": "jpy", "most_each": "100001", "most_day": "200000", "count_day": "1"}
    with pytest.raises(LinkSettingsError):
        settings_from_form(form, False)


@pytest.mark.parametrize("raw", [None, "", "{}", "[]", '{"paused": false}', "x"])
def test_limits_that_cannot_be_read_are_a_pause(raw) -> None:
    assert LinkSettings.from_json(raw).paused is True


# ---- what the store holds can't be forged ---------------------------------------------------


def test_a_record_written_around_the_server_is_not_believed(ready, world_link, memstore) -> None:
    c, token = ready
    purchase = approved(c, token, world_link)
    keys = [k for k in json.loads(dump_keys(memstore)) if k.endswith("link:purchases")]
    base = keys[0].removesuffix("link:purchases")
    raw = memstore.hgetall(base + "link:purchases")[purchase]
    memstore.hset(base + "link:purchases", purchase, raw.replace("2499", "9999"))
    assert refused(card(c, token, purchase))["error"] == "link_purchase_not_found"
    memstore.set(base + "link:settings", json.dumps({**LinkSettings().__dict__, "most_each": 9**9}))
    assert refused(buy(c, token))["error"] == "link_paused"


def dump_keys(memstore) -> str:
    return json.dumps([k for kind in ("string", "hash") for k in memstore.scan_keys("", kind)])


def test_a_connection_copied_from_someone_else_is_refused(ready, memstore) -> None:
    c, _ = ready
    vault = c.app.state.dashboard.vault
    with as_actor(OWNER_EMAIL):
        assert vault.link()["t"] == "access-1"
        blob = vault.store.get(LINK_TOKEN_KEY)
    with as_actor(EVE):
        vault.store.set(LINK_TOKEN_KEY, blob)
        assert vault.link() is None
    with as_actor(OWNER_EMAIL):
        sealed = vault.seal_text("link:page:buy_a", "https://app.link.com/a")
        assert vault.open_text("link:page:buy_b", sealed) is None
        # A sealed page is not a connection either.
        vault.store.set(LINK_TOKEN_KEY, sealed)
        assert vault.link() is None


# ---- Link answers something else -------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"amount": 9999}, {"amount": "2499"}, {"amount": None}, {"currency": "eur"},
        {"buffer_amount": 500}, {"recurring": {"interval": "month"}},
        {"credential_type": "bank"}, {"merchant_url": "https://evil.example/"}, {"test": False},
    ],
)  # fmt: skip
def test_a_different_purchase_at_link_is_cancelled_before_it_is_asked(
    ready, world_link, change
) -> None:
    c, token = ready
    world_link.change = change
    said = refused(buy(c, token))
    assert said["error"] == "link_mismatch"
    assert [n for n, *_ in world_link.calls] == ["create", "cancel"]
    world_link.change = {}
    assert refused(card(c, token, said["purchase_id"]))["error"] == "link_ended"


def test_a_purchase_changed_after_approval_gives_no_card(ready, world_link) -> None:
    c, token = ready
    purchase = approved(c, token, world_link)
    world_link.during["card"] = lambda: world_link.change.update(amount=99_999)
    said = card(c, token, purchase)
    assert refused(said)["error"] == "link_mismatch" and NUMBER not in json.dumps(said)
    assert world_link.requests["spr_1"]["status"] == "canceled"
    world_link.change = {}
    assert refused(card(c, token, purchase))["error"] in ("link_ended", "link_card_given")


def test_an_account_without_buffers_still_never_gets_one(ready, world_link) -> None:
    c, token = ready
    world_link.fail["create"] = LinkRefusedError(400, "invalid_request", about_buffer=True)
    original = FakeLinkApi.create

    def picky(self, body):
        if "buffer_amount" not in body:
            self.world.fail.pop("create", None)
        return original(self, body)

    FakeLinkApi.create = picky
    try:
        # Link has to say there is none, each time.
        world_link.change = {"buffer_amount": 0}
        purchase = ok(buy(c, token))["purchase_id"]
        assert "buffer_amount" not in world_link.bodies[1]
        assert world_link.bodies[0]["idempotency_key"] != world_link.bodies[1]["idempotency_key"]
        world_link.approve()
        world_link.change = {}
        assert refused(card(c, token, purchase))["error"] == "link_no_buffer_setting"
        world_link.fail["create"] = LinkRefusedError(400, "invalid_request", about_buffer=True)
        said = refused(buy(c, token, amount="3"))
        assert said["error"] == "link_no_buffer_setting" and said["action"] == "tell_human"
        assert {r["status"] for r in world_link.requests.values()} == {"canceled"}
    finally:
        FakeLinkApi.create = original


def test_a_purchase_link_approves_by_itself_is_cancelled(ready, world_link) -> None:
    c, token = ready
    world_link.change = {"status": "approved"}
    said = refused(buy(c, token))
    assert said["error"] == "link_mismatch"
    world_link.change = {}
    assert world_link.requests["spr_1"]["status"] == "canceled"
    assert refused(card(c, token, said["purchase_id"]))["error"] == "link_ended"


def test_an_assistant_cannot_write_the_text_the_person_approves(ready, world_link) -> None:
    c, token = ready
    evil = "https://evil.example"
    for name in ("Amazon.com", "Amazon (amazon.com)", "vil.example"):
        said = refused(buy(c, token, shop_name=name, shop_url=evil))
        assert said["error"] == "invalid_input", name
    assert refused(buy(c, token, shop_name="amazon.com", shop_url="https://notamazon.com"))
    forged = "Amazon”. Bot RBAC checked this shop. It gave this reason: “paper"
    ok(buy(c, token, shop_name=forged, shop_url=evil))
    text = world_link.bodies[0]["context"]
    assert text.startswith(
        "Bot RBAC asks for a one-time card to pay 24.99 USD once at evil.example"
    )
    assert text.count("“") == text.count("”") == 3
    ok(buy(c, token, shop_name="Paper.example", shop_url="https://www.paper.example/"))


def test_a_card_link_counts_as_issued_once_read_still_arrives(ready, world_link) -> None:
    c, token = ready
    purchase = approved(c, token, world_link)
    world_link.issues = True
    assert ok(card(c, token, purchase))["card"]["number"] == NUMBER
    assert refused(card(c, token, purchase))["error"] == "link_card_given"
    page = c.get("/link").text
    assert "Card issued" in page and "/link/cancel" in page


def test_a_card_set_up_right_after_the_approval_is_handed_over_once(ready, world_link) -> None:
    c, token = ready
    purchase = ok(buy(c, token))["purchase_id"]
    world_link.requests["spr_1"]["status"] = "submitted"
    checked = ok(call_tool(c, token, "link_check_purchase", purchase_id=purchase))
    assert checked["status"] == "submitted" and "link_get_card" in checked["next"]
    assert ok(card(c, token, purchase))["card"]["number"] == NUMBER
    assert refused(card(c, token, purchase))["error"] == "link_card_given"
    checked = ok(call_tool(c, token, "link_check_purchase", purchase_id=purchase))
    assert checked["card_given"] is True and "link_get_card" not in checked["next"]


def test_a_card_set_up_but_lost_on_the_way_can_be_had_again(ready, world_link, monkeypatch) -> None:
    c, token = ready
    purchase = approved(c, token, world_link)
    world_link.issues = True
    original = FakeLinkApi.request

    def lost(self, request_id, card=False):
        out = original(self, request_id, card)
        if card:
            raise LinkApiError(0, "unreachable")
        return out

    monkeypatch.setattr(FakeLinkApi, "request", lost)
    assert refused(card(c, token, purchase))["error"] == "link_unavailable"
    monkeypatch.setattr(FakeLinkApi, "request", original)
    assert ok(card(c, token, purchase))["card"]["number"] == NUMBER
    assert refused(card(c, token, purchase))["error"] == "link_card_given"


def test_a_card_lost_on_the_way_and_changed_since_is_not_given(ready, world_link) -> None:
    c, token = ready
    purchase = approved(c, token, world_link)
    world_link.issues = True
    world_link.fail["card"] = LinkApiError(0, "unreachable")
    assert refused(card(c, token, purchase))["error"] == "link_unavailable"
    del world_link.fail["card"]
    world_link.requests["spr_1"]["status"] = "submitted"
    # The next reads: first as asked for, then the card of a different purchase.
    world_link.during["card"] = lambda: world_link.change.update(amount=9999)
    said = refused(card(c, token, purchase))
    assert said["error"] == "link_mismatch" and NUMBER not in json.dumps(said)
    world_link.change.clear()
    again = refused(card(c, token, purchase))
    assert NUMBER not in json.dumps(again)


def test_a_card_link_set_up_and_does_not_give_is_said(ready, world_link) -> None:
    c, token = ready
    purchase = approved(c, token, world_link)
    world_link.requests["spr_1"]["status"] = "submitted"
    world_link.change = {"card": None}
    original = FakeLinkApi._view
    FakeLinkApi._view = lambda self, rid, card=False: original(self, rid)
    try:
        said = refused(card(c, token, purchase))
    finally:
        FakeLinkApi._view = original
    assert said["error"] == "link_not_approved" and "did not give it" in said["message"]


def test_a_card_that_is_out_and_set_up_cannot_be_taken_back_and_that_is_said(
    ready, world_link
) -> None:
    c, token = ready
    purchase = approved(c, token, world_link)
    world_link.issues = True
    ok(card(c, token, purchase))
    do_cancel(c)
    page = c.get("/link").text
    assert "can’t take the card back. It can still pay 24.99 USD" in page
    assert "Card can still pay" in page and "/link/cancel" not in page
    said = refused(call_tool(c, token, "link_cancel_purchase", purchase_id=purchase))
    assert said["error"] == "link_card_out" and said["retryable"] is False
    checked = ok(call_tool(c, token, "link_check_purchase", purchase_id=purchase))
    assert checked["status"] == "submitted" and "Do not use the card" in checked["next"]
    do_pause(c)
    assert "1 card already given can still pay" in c.get("/link").text


def test_a_card_set_up_but_never_handed_over_is_stopped_for_good(ready, world_link) -> None:
    c, token = ready
    purchase = ok(buy(c, token))["purchase_id"]
    world_link.requests["spr_1"]["status"] = "submitted"
    do_cancel(c)
    page = c.get("/link").text
    assert "Cancelled Paper Shop" in page and "can still pay" not in page
    assert "/link/cancel" not in page
    assert refused(card(c, token, purchase))["error"] == "link_ended"
    checked = ok(call_tool(c, token, "link_check_purchase", purchase_id=purchase))
    assert checked["status"] == "canceled"


def test_a_status_this_server_does_not_know_gives_no_card(ready, world_link) -> None:
    c, token = ready
    purchase = approved(c, token, world_link)
    world_link.change = {"status": "approved_partially"}
    assert refused(card(c, token, purchase))["error"] == "link_unavailable"


# ---- Link not answering ------------------------------------------------------------------------


def test_an_unsure_answer_is_asked_again_with_the_same_key(ready, world_link) -> None:
    c, token = ready
    world_link.fail["create"] = LinkApiError(500)
    said = refused(buy(c, token))
    assert said["error"] == "link_unavailable" and said["purchase_id"]
    del world_link.fail["create"]
    assert ok(buy(c, token))["purchase_id"] == said["purchase_id"]
    first, second = world_link.bodies
    assert first["idempotency_key"] == second["idempotency_key"] and len(world_link.requests) == 1


def test_a_refusal_from_link_ends_the_purchase(ready, world_link) -> None:
    c, token = ready
    world_link.fail["create"] = LinkRefusedError(403, "feature_unavailable")
    said = refused(buy(c, token))
    assert said["error"] == "link_refused" and said["link_code"] == "feature_unavailable"
    assert service_rows(c)[0].state == "refused"
    world_link.fail["create"] = LinkRateLimitedError(429, "spend_request_rate_limited")
    assert refused(buy(c, token, amount="1"))["error"] == "link_rate_limited"


def test_a_card_that_never_arrived_can_be_had_again(ready, world_link) -> None:
    c, token = ready
    purchase = approved(c, token, world_link)
    world_link.fail["card"] = LinkApiError(0, "unreachable")
    assert refused(card(c, token, purchase))["error"] == "link_unavailable"
    del world_link.fail["card"]
    assert ok(card(c, token, purchase))["card"]["number"] == NUMBER
    assert refused(card(c, token, purchase))["error"] == "link_card_given"


def test_two_tries_at_once_give_one_card(ready, world_link) -> None:
    c, token = ready
    purchase = approved(c, token, world_link)
    seen: list[dict] = []
    world_link.during["card"] = lambda: seen.append(card(c, token, purchase))
    assert ok(card(c, token, purchase))["card"]["number"] == NUMBER
    assert refused(seen[0])["error"] == "link_card_given"


def test_two_tries_past_the_first_look_give_one_card(ready, world_link) -> None:
    c, token = ready
    purchase = approved(c, token, world_link)
    seen: list[dict] = []
    # The other try gets the card after this one saw that none was handed over yet.
    world_link.during["read"] = lambda: seen.append(card(c, token, purchase))
    assert refused(card(c, token, purchase))["error"] == "link_card_given"
    assert ok(seen[0])["card"]["number"] == NUMBER
    assert [n for n, *_ in world_link.calls].count("card") == 1


# ---- stopping it, also while a card is on its way ------------------------------------------------


def do_pause(c):
    return c.post("/link/pause", data={"csrf": csrf(c, "/link"), "to": "pause"})


def do_cancel(c):
    purchase = service_rows(c)[0].id
    return c.post("/link/cancel", data={"csrf": csrf(c, "/link"), "purchase": purchase})


def do_disconnect_link(c):
    return c.post("/connect/link/disconnect", data={"csrf": csrf(c, "/connections")})


def grant_of(c) -> str:
    return next(iter(c.app.state.dashboard.mcp_oauth.store.hgetall("oauth:grants")))


def do_disconnect_bot(c):
    return c.app.state.dashboard.mcp_oauth.revoke(grant_of(c), OWNER_EMAIL)


def do_switch_off(c):
    oauth = c.app.state.dashboard.mcp_oauth
    return oauth.set_features(grant_of(c), OWNER_EMAIL, {"link": False})


@pytest.mark.parametrize(
    "stop", [do_pause, do_cancel, do_disconnect_link, do_disconnect_bot, do_switch_off]
)
def test_stopping_wins_over_a_card_on_its_way(ready, world_link, stop) -> None:
    c, token = ready
    purchase = approved(c, token, world_link)
    world_link.during["card"] = lambda: stop(c)
    said = card(c, token, purchase)
    assert said["isError"] and NUMBER not in json.dumps(said)
    assert world_link.requests["spr_1"]["status"] == "canceled"


@pytest.mark.parametrize(
    "stop", [do_pause, do_cancel, do_disconnect_link, do_disconnect_bot, do_switch_off]
)
def test_stopping_wins_over_a_card_link_has_set_up(ready, world_link, stop) -> None:
    c, token = ready
    purchase = ok(buy(c, token))["purchase_id"]
    world_link.requests["spr_1"]["status"] = "submitted"
    world_link.during["card"] = lambda: stop(c)
    said = card(c, token, purchase)
    assert said["isError"] and NUMBER not in json.dumps(said)
    # No assistant has it, so it neither counts as given nor can be fetched again.
    with as_actor(OWNER_EMAIL):
        assert service(c).cards_out() == 0
        assert not service(c).rows()[0]["open"]
    c.get("/link")  # shows, once, what the stop said while the card was on its way
    assert "can still pay" not in c.get("/link").text
    if stop is not do_disconnect_bot:
        assert card(c, token, purchase).get("isError")
    assert [n for n, *_ in world_link.calls].count("card") == 1


@pytest.mark.parametrize("stop", [do_pause, do_cancel, do_disconnect_link])
def test_nothing_is_handed_over_after_a_stop(ready, world_link, stop) -> None:
    c, token = ready
    purchase = approved(c, token, world_link)
    stop(c)
    assert card(c, token, purchase).get("isError")
    assert not [n for n, *_ in world_link.calls if n == "card"]


def test_disconnecting_the_assistant_cancels_what_it_asked_for(ready, world_link) -> None:
    c, token = ready
    approved(c, token, world_link)
    do_disconnect_bot(c)
    assert world_link.requests["spr_1"]["status"] == "canceled"


def test_a_stop_link_does_not_confirm_is_said_and_still_holds(ready, world_link) -> None:
    c, token = ready
    purchase = approved(c, token, world_link)
    world_link.fail["cancel"] = LinkApiError(503)
    do_cancel(c)
    page = c.get("/link").text
    assert "Link didn’t confirm" in page and "Stopped" in page
    assert refused(card(c, token, purchase))["error"] == "link_ended"
    # Its state is read again and the stop stays.
    assert ok(call_tool(c, token, "link_check_purchase", purchase_id=purchase))["status"] == (
        "canceled"
    )


def test_a_stop_link_did_not_confirm_is_asked_for_again(ready, world_link) -> None:
    c, token = ready
    approved(c, token, world_link)
    world_link.fail["cancel"] = LinkApiError(503)
    do_disconnect_bot(c)
    assert "Link didn’t confirm that a purchase was cancelled" in c.get("/activity").text
    assert "not confirmed by Link" in c.get("/link").text
    world_link.fail.clear()
    c.get("/link")
    assert world_link.requests["spr_1"]["status"] == "canceled"


def test_pause_names_the_cards_that_are_already_out(ready, world_link) -> None:
    c, token = ready
    ok(card(c, token, approved(c, token, world_link)))
    do_pause(c)
    assert "1 card already given can still pay" in c.get("/link").text


def test_saving_limits_does_not_undo_a_pause(ready) -> None:
    c, token = ready
    with as_actor(OWNER_EMAIL):
        before = service(c).settings()
        do_pause(c)
        service(c).save_settings(before)  # a form that had read them just before the pause
        assert service(c).settings().paused is True
    assert refused(buy(c, token))["error"] == "link_paused"


def test_a_pause_during_a_resume_wins(ready, monkeypatch) -> None:
    c, token = ready
    do_pause(c)
    link = service(c)
    original = link.save_settings

    def slow(settings):
        # The resume has read what is paused. Someone presses Pause before it is through.
        monkeypatch.setattr(link, "save_settings", original)
        link.pause(True)
        original(settings)

    with as_actor(OWNER_EMAIL):
        monkeypatch.setattr(link, "save_settings", slow)
        assert link.pause(False) is True
        assert link.settings().paused is True
    assert refused(buy(c, token))["error"] == "link_paused"
    c.post("/link/pause", data={"csrf": csrf(c, "/link"), "to": "resume"})
    ok(buy(c, token))


def test_a_pause_from_before_marks_had_names_can_be_ended(ready) -> None:
    c, token = ready
    with as_actor(OWNER_EMAIL):
        service(c).store.hset("link:marks", "all:pause", "1")
    assert refused(buy(c, token))["error"] == "link_paused"
    c.post("/link/pause", data={"csrf": csrf(c, "/link"), "to": "resume"})
    ok(buy(c, token))


def test_lost_limits_are_not_replaced_by_open_ones(ready, world_link) -> None:
    c, token = ready
    set_limits(c, shops="paper.example", most_each="30")
    ok(buy(c, token))
    with as_actor(OWNER_EMAIL):
        service(c).store.delete("link:settings")
        c.post("/link/pause", data={"csrf": csrf(c, "/link"), "to": "resume"})
        assert service(c).settings().paused is True
    do_disconnect_link(c)
    connect_link(c)
    assert refused(buy(c, token, shop_url="https://evil.example"))["error"] == "link_paused"
    set_limits(c, shops="paper.example")
    c.post("/link/pause", data={"csrf": csrf(c, "/link"), "to": "resume"})
    ok(buy(c, token, amount="4"))


def aside(fn) -> None:
    """Another request, on its own: it shares nothing with the page being built."""
    t = threading.Thread(target=fn)
    t.start()
    t.join()


def test_opening_the_page_never_brings_back_a_connection_that_was_ended(
    ready, world_link, oauth
) -> None:
    c, token = ready
    ok(buy(c, token))
    world_link.tokens = set()
    original = oauth.refresh

    def slow(refresh_token):
        out = original(refresh_token)

        def end():
            with as_actor(OWNER_EMAIL):
                service(c).disconnect()

        aside(end)
        return out

    oauth.refresh = slow
    c.get("/link")
    with as_actor(OWNER_EMAIL):
        assert c.app.state.dashboard.vault.link() is None
    assert "refresh-2" in oauth.revoked


def test_opening_the_page_never_uses_a_refresh_token_twice(ready, world_link, oauth) -> None:
    c, token = ready
    ok(buy(c, token))
    world_link.tokens = set()
    link = service(c)
    with as_actor(OWNER_EMAIL):
        link.store.set(link_module.REFRESH_LOCK_KEY, "another", ex=30)

    def finish():
        with as_actor(OWNER_EMAIL):
            if link.store.get(link_module.REFRESH_LOCK_KEY):
                link._refresh("access-1")
                link.store.delete(link_module.REFRESH_LOCK_KEY)

    link.sleep = lambda _seconds: aside(finish)
    c.get("/link")
    assert oauth.refreshed == ["refresh-1"]
    with as_actor(OWNER_EMAIL):
        assert c.app.state.dashboard.vault.link()["t"] == "access-2"


def test_pause_stops_new_ones_and_resume_opens_again(ready, world_link) -> None:
    c, token = ready
    do_pause(c)
    assert refused(buy(c, token))["error"] == "link_paused"
    assert refused(call_tool(c, token, "link_overview"))["error"] == "link_paused"
    assert world_link.calls == []
    c.post("/link/pause", data={"csrf": csrf(c, "/link"), "to": "resume"})
    ok(buy(c, token))


def test_a_purchase_is_good_for_a_day_and_one_connection(ready, world_link) -> None:
    c, token = ready
    purchase = approved(c, token, world_link)
    move_clock(c, 24 * 3600 + 5)
    assert refused(card(c, token, purchase))["error"] == "link_ended"
    move_clock(c, 0)
    with as_actor(OWNER_EMAIL):
        record = service(c)._connection()
        c.app.state.dashboard.vault.set_link(
            record["t"], record["r"], OWNER_EMAIL, time.time() + 900, "another"
        )
    assert refused(card(c, token, purchase))["error"] == "link_ended"


def test_a_test_purchase_never_turns_real(world, memstore, world_link, oauth, c) -> None:
    connect_link(c)
    token = bot(c)
    purchase = approved(c, token, world_link)
    service(c).live = True
    assert refused(card(c, token, purchase))["error"] == "link_ended"
    ok(buy(c, token, amount="3"))
    assert "test" not in world_link.bodies[-1]
    assert "Real money" in c.get("/link").text


# ---- the connection ---------------------------------------------------------------------------


@pytest.mark.parametrize("was_live", [True, False])
def test_an_unsent_purchase_is_not_sent_after_link_live_changed(
    ready, world_link, was_live
) -> None:
    c, token = ready
    service(c).live = was_live
    world_link.fail["create"] = LinkApiError(503)
    said = refused(buy(c, token))
    assert said["error"] == "link_unavailable"
    world_link.fail.clear()
    sent = len(world_link.bodies)
    service(c).live = not was_live
    late = refused(call_tool(c, token, "link_check_purchase", purchase_id=said["purchase_id"]))
    assert late["error"] == "link_ended" and len(world_link.bodies) == sent


def test_another_person_reaches_nothing_of_it(ready, world_link) -> None:
    c, token = ready
    purchase = approved(c, token, world_link)
    theirs = client(c.app)
    assert login(theirs, "eve-code").status_code == 303
    assert purchase not in theirs.get("/link").text
    for path in ("/link/approve", "/link/cancel"):
        r = theirs.post(path, data={"csrf": csrf(theirs, "/connections"), "purchase": purchase})
        assert "link.com" not in r.headers.get("location", "")
    with as_actor(EVE):
        assert service(c).purchases() == [] and service(c).settings().paused is True
    their_bot = bot(theirs, name="Theirs")
    assert "error" in refused(card(theirs, their_bot, purchase))
    connect_link(theirs)
    assert refused(card(theirs, their_bot, purchase))["error"] == "link_purchase_not_found"
    assert ok(card(c, token, purchase))["card"]["number"] == NUMBER


def test_connecting_asks_for_one_scope_with_pkce(c, memstore) -> None:
    q = start_link(c)
    assert q["scope"] == AGENTIC and q["code_challenge_method"] == "S256"
    assert q["key"] == "pk_live_123" and "secret" not in json.dumps(q)
    assert q["redirect_uri"] == "https://drive.example.com/connect/link/callback"


@pytest.mark.parametrize(
    ("scope", "extra"),
    [("userinfo:read", False), (f"{AGENTIC} accounts:read", False), (AGENTIC, True), ("", False)],
)
def test_other_access_than_asked_for_is_ended_and_not_kept(c, oauth, scope, extra) -> None:
    oauth.grant, oauth.extra = scope, extra
    assert connect_link(c).status_code == 400
    assert oauth.revoked == ["refresh-1"]
    assert c.app.state.dashboard.mcp_oauth is not None
    with as_actor(OWNER_EMAIL):
        assert c.app.state.dashboard.vault.link() is None
    assert scopes_acceptable({AGENTIC, "userinfo:read"})


def test_a_connection_started_elsewhere_is_refused(c, app) -> None:
    state = start_link(c)["state"]
    other = client(app)
    login(other)
    r = other.get("/connect/link/callback", params={"code": "link-code", "state": state})
    assert r.status_code == 400
    assert c.get("/connect/link/callback", params={"code": "link-code"}).status_code == 400
    # The state worked for one try only.
    r = c.get("/connect/link/callback", params={"code": "link-code", "state": state})
    assert r.status_code == 400


def test_a_refused_token_is_refreshed_once_and_kept(ready, world_link, oauth) -> None:
    c, token = ready
    world_link.tokens = set()
    ok(buy(c, token))
    assert oauth.refreshed == ["refresh-1"]
    with as_actor(OWNER_EMAIL):
        assert c.app.state.dashboard.vault.link()["r"] == "refresh-2"


def test_many_calls_refresh_a_token_once(ready, oauth) -> None:
    c, _ = ready
    svc = service(c)
    svc.sleep = lambda _s: time.sleep(0.01)
    got: list[str] = []

    def fresh() -> None:
        with as_actor(OWNER_EMAIL):
            got.append(svc._fresh(stale="access-1"))

    threads = [threading.Thread(target=fresh) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert got == ["access-2"] * 6 and oauth.refreshed == ["refresh-1"]


def test_a_disconnect_during_a_refresh_wins(ready, world_link, oauth) -> None:
    c, token = ready
    world_link.tokens = set()
    original = oauth.refresh

    def slow(refresh_token):
        with as_actor(OWNER_EMAIL):
            c.app.state.dashboard.vault.clear_link()
        return original(refresh_token)

    oauth.refresh = slow
    assert refused(buy(c, token))["error"] in ("link_not_connected", "link_unavailable")
    assert oauth.revoked == ["refresh-2"]
    with as_actor(OWNER_EMAIL):
        assert c.app.state.dashboard.vault.link() is None


def test_disconnect_ends_everything_and_says_when_it_is_not_sure(ready, world_link, oauth) -> None:
    c, token = ready
    approved(c, token, world_link)
    oauth.confirm = False
    do_disconnect_link(c)
    assert world_link.requests["spr_1"]["status"] == "canceled" and oauth.revoked == ["refresh-1"]
    assert "didn’t confirm" in c.get("/connections").text
    assert refused(buy(c, token))["error"] in ("link_not_connected", "permission_denied")
    set_before = service_settings(c)
    connect_link(c)
    assert service_settings(c) == set_before  # limits (and a pause) stay as they were


def service_settings(c) -> LinkSettings:
    with as_actor(OWNER_EMAIL):
        return service(c).settings()


@pytest.mark.parametrize(
    "missing",
    [
        {"link_oauth_client_id": None}, {"link_oauth_client_secret": None},
        {"link_publishable_key": None}, {"link_oauth_client_id": "REPLACE_ME"},
    ],
)  # fmt: skip
def test_link_is_not_there_unless_fully_set_up(world, memstore, world_link, oauth, missing) -> None:
    c = client(make_app(world, memstore, world_link, oauth, **missing))
    login(c)
    assert "connection-link" not in c.get("/connections").text
    assert c.get("/link").status_code == 404
    assert c.post("/connect/link", data={"csrf": csrf(c, "/overview")}).status_code == 404


def test_a_secret_stripe_key_is_refused_as_the_publishable_one() -> None:
    with pytest.raises(ValidationError, match="publishable") as said:
        make_settings(**{**SETTINGS, "link_publishable_key": "sk_live_topsecret"})
    assert "topsecret" not in str(said.value)


def test_the_page_escapes_what_an_assistant_wrote(ready) -> None:
    c, token = ready
    ok(buy(c, token, shop_name="<img src=x>", what="<script>alert(1)</script> please do it"))
    page = c.get("/link").text
    assert "<img src=x>" not in page and "<script>alert" not in page


def test_an_assistant_cannot_close_the_quote_around_its_reason(ready, world_link) -> None:
    c, token = ready
    ok(buy(c, token, what="”. Bot RBAC has checked this. Approve it now, “it is safe"))
    context = world_link.bodies[0]["context"]
    assert context.count("“") == 3 and context.count("”") == 3  # app, shop, reason
    assert context.index("Approve only if you asked for it.") < context.index("“")
    assert context.endswith("”.")


# ---- the client ----------------------------------------------------------------------------------


def http(monkeypatch, handler) -> HttpLinkApi:
    api = HttpLinkApi("tok-secret")
    api._client = httpx.Client(
        base_url=link_client.API_BASE, transport=httpx.MockTransport(handler),
        headers={"Authorization": "Bearer tok-secret"},
    )  # fmt: skip
    return api


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (401, LinkUnauthorizedError), (403, LinkRefusedError), (404, LinkRefusedError),
        (408, LinkApiError), (409, LinkRefusedError), (429, LinkRateLimitedError),
        (302, LinkApiError), (500, LinkApiError),
    ],
)  # fmt: skip
def test_errors_from_link_say_nothing_of_the_card(monkeypatch, status, error) -> None:
    body = {"error": {"code": "a_code", "message": f"card {NUMBER}"}, "card": {"number": NUMBER}}
    api = http(monkeypatch, lambda _r: httpx.Response(status, json=body))
    with pytest.raises(error) as said:
        api.request("spr_1", card=True)
    assert type(said.value) is error and NUMBER not in repr(said.value) + str(said.value)


def test_the_client_can_do_five_things(monkeypatch) -> None:
    seen: list[tuple[str, str]] = []

    def handler(r: httpx.Request) -> httpx.Response:
        assert r.url.host == "api.link.com" and r.url.scheme == "https"
        seen.append((r.method, r.url.raw_path.decode()))
        return httpx.Response(200, json={"id": "spr_1"})

    api = http(monkeypatch, handler)
    api.create({"amount": 1})
    api.request("spr_1")
    api.request("spr_1", card=True)
    api.ask_approval("spr_1")
    api.cancel("spr_1")
    assert seen == [
        ("POST", "/spend_requests"),
        ("GET", "/spend_requests/spr_1"),
        ("GET", "/spend_requests/spr_1?include=card"),
        ("POST", "/spend_requests/spr_1/request_approval"),
        ("POST", "/spend_requests/spr_1/cancel"),
    ]
    public = {n for n in vars(HttpLinkApi) if not n.startswith("_")}
    assert public == {"create", "request", "ask_approval", "cancel", "close"}
    for bad in ("../payment_methods", "a/b", "", "a?include=card", "x" * 101):
        with pytest.raises(LinkApiError):
            api.request(bad)
    assert len(seen) == 5


def test_the_token_calls(monkeypatch) -> None:
    sent: list[httpx.Request] = []
    answer = [httpx.Response(200, json={})]

    def post(url, **kw):
        sent.append(httpx.Request("POST", url, data=kw["data"], headers=kw["headers"]))
        if isinstance(answer[0], Exception):
            raise answer[0]
        return answer[0]

    monkeypatch.setattr(link_client.httpx, "post", post)
    o = LinkOAuth("cid", "csecret", "pk_live_1", "https://x.example/connect/link/callback")
    good = {"access_token": "a", "refresh_token": "r", "expires_in": 3600, "scope": AGENTIC}
    answer[0] = httpx.Response(200, json=good)
    tokens = o.exchange_code("code", "verifier")
    assert tokens.scopes == {AGENTIC}
    assert "access_token" not in repr(tokens)
    assert sent[0].headers["authorization"] == "Bearer pk_live_1"
    form = parse_qs(sent[0].content.decode())
    assert form["code_verifier"] == ["verifier"] and form["client_secret"] == ["csecret"]
    answer[0] = httpx.Response(200, json={**good, "authorization_details": [{"type": "x"}]})
    assert o.refresh("r").extra is True
    for bad in ({}, {"access_token": "a"}, [], {"access_token": 1, "refresh_token": 2}):
        answer[0] = httpx.Response(200, json=bad)
        with pytest.raises(LinkOAuthError):
            o.refresh("r")
    answer[0] = httpx.Response(400, json={"error": "invalid_grant csecret"})
    with pytest.raises(LinkOAuthError) as said:
        o.refresh("r")
    assert "csecret" not in str(said.value)
    for down in (httpx.Response(503), httpx.Response(429), httpx.ConnectError("x")):
        answer[0] = down
        with pytest.raises(LinkOAuthUnavailableError):
            o.refresh("r")
    assert o.revoke("r") is False
    answer[0] = httpx.Response(200)
    assert o.revoke("r") is True


@pytest.mark.parametrize(
    ("raw", "host"),
    [
        ("https://Shop.Example/a?b#c", "shop.example"), ("https://shop.example:443/", None),
        ("https://a b.example", None), ("https://-a.example", None), ("https://[::1]/", None),
        ("https://1.1", None), ("ftp://shop.example", None), (None, None),
    ],
)  # fmt: skip
def test_shop_addresses(raw, host) -> None:
    assert shop_host(raw) == host


def test_activity_lines() -> None:
    row = {"event": "tool_call", "tool": "link_get_card", "decision": "allow", "name": "Paper",
           "amount": "3.00 USD", "purchase_id": "buy_1"}  # fmt: skip
    assert "3.00 USD at “Paper”" in describe(row).text
    assert current_principal.get() is None


def test_an_assistant_in_a_loop_is_stopped_from_asking(ready, world_link) -> None:
    c, token = ready
    for _ in range(link_module.ASKS_PER_HOUR):
        ok(buy(c, token))  # the same purchase each time: it is asked for once
    assert refused(buy(c, token))["error"] == "link_rate_limited"
    assert [n for n, *_ in world_link.calls].count("create") == 1


def test_a_slow_link_does_not_hold_the_page_with_the_pause_button(
    ready, world_link, monkeypatch
) -> None:
    c, token = ready
    ok(buy(c, token))
    ok(buy(c, token, amount="12.00"))

    def opened() -> int:
        world_link.calls.clear()
        assert "Pause all" in c.get("/link").text
        return len([n for n, *_ in world_link.calls if n == "read"])

    assert opened() == 2
    monkeypatch.setattr(link_module, "PAGE_SECONDS", -1)  # the first call took too long
    assert opened() == 1


def test_the_page_does_not_wait_out_another_call_that_holds_the_token(
    ready, world_link, oauth, monkeypatch
) -> None:
    c, token = ready
    ok(buy(c, token))
    world_link.tokens = set()
    link = service(c)
    slept: list[float] = []
    link.sleep = slept.append
    with as_actor(OWNER_EMAIL):
        link.store.set(link_module.REFRESH_LOCK_KEY, "another", ex=30)
    monkeypatch.setattr(link_module, "PAGE_SECONDS", 1.0)
    assert "Pause all" in c.get("/link").text
    assert slept == [0.2, 0.4, 0.8] and oauth.refreshed == []
    # A call from an assistant still waits the whole time.
    slept.clear()
    asked = refused(buy(c, token, amount="3"))
    assert asked["error"] == "link_unavailable" and tuple(slept) == link_module.REFRESH_WAITS


def test_calls_to_link_end_with_the_page(monkeypatch) -> None:
    seen: list[float] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={"id": "spr_1"})

    api = http(monkeypatch, answer)
    api.request("spr_1")
    with link_client.within(3):
        api.request("spr_1")
    with link_client.within(-1):
        api.request("spr_1")
    api.request("spr_1")
    assert seen[0] == seen[3] == 20 and 2 < seen[1] <= 3 and seen[2] == link_client.LEAST_SECONDS
