"""An Allow rests on what was there when its page opened: the file list it is for, and no
Disconnect all since. Whatever ends a connection at the same moment wins."""

import pytest

from botrbac_server import wag
from botrbac_server.auth import current_actor
from botrbac_server.mcp_oauth import AuthorizeError, AuthorizeRequest
from botrbac_server.wag import WagError
from tests.conftest import OWNER_EMAIL
from tests.dash import client, login, post
from tests.test_agent_roles import ROLE_RESOURCE, save_role
from tests.test_mcp_oauth import GROK, approved, auth_params, register
from tests.test_wag import ISSUER, Issuer


@pytest.fixture
def owner_c(p2_app):
    c = client(p2_app)
    assert login(c).status_code == 303
    for file_id in ("proj", "loose-doc"):
        assert post(c, "/grant", file_id=file_id).status_code == 303
    return c


def open_page(c, resource: str | None = None) -> None:
    client_id = register(c, GROK).json()["client_id"]
    extra = {"resource": resource} if resource else {}
    _verifier, params = auth_params(client_id, GROK, **extra)
    assert c.get("/oauth/authorize", params=params).status_code == 200


def grants(c) -> dict[str, str]:
    return c.app.state.dashboard.store.hgetall("oauth:grants")


def test_allow_is_refused_once_its_file_list_is_deleted(owner_c, capsys) -> None:
    save_role(owner_c, "Memo", "viewer", "loose-doc")
    open_page(owner_c, ROLE_RESOURCE + "memo")
    post(owner_c, "/roles/delete", slug="memo")
    r = post(owner_c, "/oauth/authorize", decision="allow")
    assert r.status_code == 403 and "nothing was allowed" in r.text
    assert grants(owner_c) == {}
    assert "oauth_approve" not in capsys.readouterr().out


def test_allow_is_refused_for_a_new_list_under_the_old_name(owner_c, monkeypatch) -> None:
    save_role(owner_c, "Memo", "viewer", "loose-doc")
    open_page(owner_c, ROLE_RESOURCE + "memo")
    post(owner_c, "/roles/delete", slug="memo")
    save_role(owner_c, "Memo", "editor", "proj")
    oauth = owner_c.app.state.dashboard.mcp_oauth
    monkeypatch.setattr(oauth, "file_list_made", lambda _slug: "2027-01-02T00:00:00+00:00")
    assert post(owner_c, "/oauth/authorize", decision="allow").status_code == 403
    assert grants(owner_c) == {}


def test_changing_a_file_list_does_not_outdate_its_page(owner_c) -> None:
    save_role(owner_c, "Memo", "viewer", "loose-doc")
    open_page(owner_c, ROLE_RESOURCE + "memo")
    post(owner_c, "/roles/save", slug="memo", name="Memo", level="viewer", item="proj")
    assert post(owner_c, "/oauth/authorize", decision="allow").status_code == 303


def test_allow_is_refused_after_disconnect_all(owner_c) -> None:
    open_page(owner_c)
    post(owner_c, "/oauth/grants/revoke-all")
    assert post(owner_c, "/oauth/authorize", decision="allow").status_code == 403
    assert grants(owner_c) == {}
    approved(owner_c, register(owner_c, GROK).json()["client_id"])  # a new page works
    assert len(grants(owner_c)) == 1


OPS = ("get", "set", "delete", "hget", "hset", "hgetall", "hdel", "set_if_absent")


def at_each_store_call(monkeypatch, kind, run, fire) -> int:
    """Run `run` once per store call it makes, with `fire` just before that call."""
    state = {"n": 0, "at": 0, "busy": True}

    def wrap(name):
        real = getattr(kind, name)

        def call(self, *args, **kwargs):
            if not state["busy"]:
                state["n"] += 1
                if state["n"] == state["at"]:
                    state["busy"] = True
                    fire()
                    state["busy"] = False
            return real(self, *args, **kwargs)

        return call

    for name in OPS:
        monkeypatch.setattr(kind, name, wrap(name))
    while True:
        state.update(n=0, at=state["at"] + 1, busy=False)
        run(state)
        state["busy"] = True
        if state["n"] < state["at"]:
            return state["at"] - 1


@pytest.mark.parametrize("what", ["disconnect all", "delete the list"])
@pytest.mark.parametrize("how", ["allow", "trust"])
def test_ending_at_any_moment_of_an_allow_wins(owner_c, memstore, monkeypatch, what, how) -> None:
    monkeypatch.setattr(wag, "fetch_json", Issuer().fetch)
    ctx = owner_c.app.state.dashboard
    oauth, lists = ctx.mcp_oauth, ctx.agent_roles
    current = current_actor.set(OWNER_EMAIL)
    client_id = register(owner_c, GROK).json()["client_id"]
    _v, params = auth_params(client_id, GROK, resource=ROLE_RESOURCE + "memo")
    request = oauth.parse_authorize(params)
    assert isinstance(request, AuthorizeRequest)

    def fire() -> None:
        if what == "disconnect all":
            oauth.revoke_all(OWNER_EMAIL)
            return
        oauth.revoke_all(OWNER_EMAIL, agent_role="memo")
        lists.delete("memo")
        oauth.revoke_all(OWNER_EMAIL, agent_role="memo")

    left: list[int] = []

    def run(state) -> None:
        state["busy"] = True
        save_role(owner_c, "Memo", "viewer", "loose-doc")
        seen = oauth.before_allow(OWNER_EMAIL, "memo")
        state["busy"] = False
        try:
            if how == "allow":
                oauth.approve(OWNER_EMAIL, request, "viewer", None, seen)
            else:
                oauth.trust_issuer(OWNER_EMAIL, ISSUER, agent_role="memo")
        except (AuthorizeError, WagError):
            pass
        state["busy"] = True
        if state["n"] >= state["at"] and grants(owner_c):
            left.append(state["at"])
        oauth.revoke_all(OWNER_EMAIL)

    try:
        assert at_each_store_call(monkeypatch, type(memstore), run, fire) > 5
    finally:
        current_actor.reset(current)
    if how == "trust" and what == "disconnect all":
        # Trusting has no page kept from before: a Disconnect all that ended before it
        # began is simply the earlier of the two.
        left = [at for at in left if at > 3]
    assert left == []
