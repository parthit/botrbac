"""One Save per assistant on Connections. The tests submit the form the page shows, as a browser
would, so they hold whichever route it posts to."""

import json
from html.parser import HTMLParser

import pytest

from scoped_drive_mcp.mcp_oauth import McpOAuth
from tests.conftest import OWNER_EMAIL
from tests.dash import client, login
from tests.test_mcp_oauth import connect


class _Forms(HTMLParser):
    """Every form on a page: its action, and the fields a browser would send as shown."""

    def __init__(self, page: str) -> None:
        super().__init__()
        self.forms: list[dict] = []
        self._by_id: dict[str, dict] = {}
        self._open: dict | None = None
        self._select: tuple[dict, str] | None = None
        self.feed(page)

    def handle_starttag(self, tag, attrs) -> None:
        a = dict(attrs)
        if tag == "form":
            self._open = self._by_id.setdefault(a.get("id") or f"#{len(self.forms)}", _blank())
            self._open["action"] = a.get("action") or ""
            self.forms.append(self._open)
            return
        form = self._by_id.setdefault(a["form"], _blank()) if a.get("form") else self._open
        if tag == "option" and self._select:
            owner, name = self._select
            if "selected" in a or name not in owner["fields"]:
                owner["fields"][name] = a.get("value") or ""
        name = a.get("name")
        if form is None or not name or "disabled" in a:
            return
        if tag == "select":
            form["names"].add(name)
            self._select = (form, name)
        elif tag == "input":
            form["names"].add(name)
            if a.get("type") not in ("checkbox", "radio") or "checked" in a:
                form["fields"][name] = a.get("value") or "on"

    def handle_endtag(self, tag) -> None:
        if tag == "form":
            self._open = None
        elif tag == "select":
            self._select = None


def _blank() -> dict:
    return {"action": "", "names": set(), "fields": {}}


@pytest.fixture
def owner(p2_app):
    c = client(p2_app)
    assert login(c).status_code == 303
    connect(c)
    return c


@pytest.fixture
def oauth_server(p2_app) -> McpOAuth:
    return p2_app.state.dashboard.mcp_oauth


def _grant(oauth_server):
    grants = oauth_server.list_grants(OWNER_EMAIL)
    return grants[0] if grants else None


def _setting_forms(c, grant_id: str) -> list[dict]:
    """The forms on Connections that set this assistant's role or any of its switches."""
    return [
        form
        for form in _Forms(c.get("/connections").text).forms
        if form["fields"].get("grant_id") == grant_id
        and any(n == "role" or n.startswith("feature_") for n in form["names"])
    ]


def _save(c, grant_id: str, **changes: str | None):
    """Submit the card's form with these fields changed; None is a box left unticked."""
    forms = _setting_forms(c, grant_id)
    form = next(f for f in forms if "role" in f["names"])
    assert set(changes) <= form["names"], "the form with the role does not have these fields"
    fields = {k: v for k, v in {**form["fields"], **changes}.items() if v is not None}
    return c.post(form["action"], data=fields, headers={"Accept": "application/json"})


def _says_saved(c, response) -> bool:
    if response.headers.get("content-type", "").startswith("application/json"):
        return bool(response.json().get("ok"))
    if response.status_code in (302, 303):
        response = c.get(response.headers["location"])
    return response.status_code == 200 and '<div class="flash ok"' in response.text


def test_one_form_saves_the_role_and_the_switches(owner, oauth_server) -> None:
    before = _grant(oauth_server)
    assert before.role == "viewer" and before.features["mailbox"] and before.features["shared"]
    forms = _setting_forms(owner, before.id)
    assert len(forms) == 1, "the role and the switches are still separate forms"
    assert {"role", "features_shown", "feature_mailbox", "feature_shared"} <= forms[0]["names"]

    response = _save(owner, before.id, role="editor", feature_mailbox=None)

    assert _says_saved(owner, response)
    after = _grant(oauth_server)
    assert after.role == "editor"
    assert after.features == {**before.features, "mailbox": False}


def test_save_does_not_report_success_when_the_switches_were_refused(
    owner, oauth_server, monkeypatch
) -> None:
    gid = _grant(oauth_server).id
    real = McpOAuth.set_features

    def disconnected_just_before(self, *args, **kwargs):
        self.revoke(gid, OWNER_EMAIL)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(McpOAuth, "set_features", disconnected_just_before)
    response = _save(owner, gid, role="editor", feature_mailbox=None)

    grant = _grant(oauth_server)
    applied = grant is not None and grant.role == "editor" and not grant.features["mailbox"]
    assert applied or not _says_saved(owner, response), "it said Saved, but nothing was saved"


def test_changing_only_a_switch_is_not_recorded_as_a_role_change(
    owner, oauth_server, capsys
) -> None:
    gid = _grant(oauth_server).id

    def recorded(**changes) -> list[dict]:
        """The owner actions the save wrote down, which is what Activity shows."""
        capsys.readouterr()
        assert _says_saved(owner, _save(owner, gid, **changes))
        lines = [x for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
        return [r for r in map(json.loads, lines) if r.get("event") == "owner"]

    both = recorded(role="editor", feature_shared=None)
    assert any("editor" in map(str, r.values()) for r in both), "a new role was not recorded"

    switch_only = recorded(feature_mailbox=None)
    assert _grant(oauth_server).role == "editor"
    assert not _grant(oauth_server).features["mailbox"]
    assert switch_only, "the switch was not recorded"
    roles = [r for r in switch_only if r.get("action") == "oauth_role"]
    assert not roles, f"recorded a role change that did not happen: {roles}"
