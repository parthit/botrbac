"""Who can use an allowed item: every assistant, chosen roles, or no role (Files, Allowed)."""

import json

import pytest

from scoped_drive_mcp.agent_roles import (
    EVERYONE_FIELD,
    MAX_ROLE_ITEMS,
    MAX_ROLES,
    AgentRoleError,
    AgentRoles,
)
from scoped_drive_mcp.store import AGENT_ROLES_KEY, MemoryStore, PrefixedStore
from tests.dash import client, csrf, login, mcp_call, post
from tests.test_agent_roles import error_text, role_call, role_connect, save_role
from tests.test_role_mailbox import call_at

ALLOWED = "/files?tab=allowed"
ALL = {"a", "b", "c", "d"}


@pytest.fixture
def owner_c(p2_app):
    c = client(p2_app)
    assert login(c).status_code == 303
    for file_id in ("proj", "loose-doc", "loose-two"):
        assert post(c, "/grant", file_id=file_id).status_code == 303
    return c


def audience(c, who: str, *ids: str, roles: tuple[str, ...] = ()):
    data = {
        "csrf": csrf(c, ALLOWED),
        "action": f"audience_{who}",
        "file_id": list(ids),
        "role": list(roles),
        "next": ALLOWED,
    }
    return c.post("/files/batch", data=data)


def _roles() -> tuple[AgentRoles, PrefixedStore]:
    store = PrefixedStore(MemoryStore())
    roles = AgentRoles(store)
    roles.save("One", "viewer", ["a"], ALL)
    roles.save("Two", "viewer", ["b"], ALL)
    return roles, store


# ---- the pieces ------------------------------------------------------------


def test_everyone_adds_to_every_role_without_changing_what_roles_list() -> None:
    roles, _store = _roles()
    assert roles.shared() == ()
    assert roles.set_audience(["c", "nope", "c"], "everyone", ALL) == 1
    assert roles.shared() == ("c",)
    assert roles.get("one").items == ("a",)
    assert roles.effective("one").items == ("a", "c")
    assert roles.effective("two").items == ("b", "c")
    assert roles.effective("nobody") is None
    # The list is not a role.
    assert [r.slug for r in roles.all()] == ["one", "two"]
    assert roles.get(EVERYONE_FIELD) is None


def test_chosen_roles_and_no_role_set_membership_exactly() -> None:
    roles, _store = _roles()
    roles.set_audience(["a", "c"], "everyone", ALL)
    roles.set_audience(["a", "c"], "roles", ALL, ["two"])
    assert roles.shared() == ()
    assert roles.get("one").items == () and roles.get("two").items == ("b", "a", "c")
    roles.set_audience(["b", "c"], "none", ALL)
    assert roles.get("two").items == ("a",)
    for bad in (
        lambda: roles.set_audience(["a"], "roles", ALL, []),
        lambda: roles.set_audience(["a"], "roles", ALL, ["two", "ghost"]),
        lambda: roles.set_audience(["a"], "anyone", ALL),
        lambda: roles.set_audience(["zzz"], "everyone", ALL),
    ):
        with pytest.raises(AgentRoleError):
            bad()
    assert roles.get("two").items == ("a",) and roles.shared() == ()


def test_a_role_that_would_grow_too_big_changes_nothing() -> None:
    roles, _store = _roles()
    many = [f"f{n}" for n in range(MAX_ROLE_ITEMS)]
    with pytest.raises(AgentRoleError):
        roles.set_audience(many, "roles", set(many) | ALL, ["one", "two"])
    assert roles.get("one").items == ("a",) and roles.get("two").items == ("b",)


def test_a_damaged_list_adds_nothing_and_does_not_count_as_a_role() -> None:
    roles, store = _roles()
    for raw in ("{not json", json.dumps(["a"]), json.dumps({"items": "a"})):
        store.hset(AGENT_ROLES_KEY, EVERYONE_FIELD, raw)
        assert roles.shared() == () and roles.effective("one").items == ("a",)
    store.hset(AGENT_ROLES_KEY, EVERYONE_FIELD, json.dumps({"items": ["c", "b c", 7]}))
    assert roles.shared() == ("c", "7")
    for n in range(MAX_ROLES - 2):
        roles.save(f"role {n}", "viewer", ["a"], ALL)
    with pytest.raises(AgentRoleError):
        roles.save("one more", "viewer", ["a"], ALL)


# ---- through the server ----------------------------------------------------


def test_an_item_for_every_assistant_reaches_every_role(owner_c) -> None:
    save_role(owner_c, "Folder A", "viewer", "loose-doc")
    save_role(owner_c, "Folder B", "viewer", "proj")
    error_text(role_call(owner_c, "folder-a", "read_file", file_id="loose-two"))
    done = audience(owner_c, "everyone", "loose-two")
    assert done.status_code == 303
    for slug in ("folder-a", "folder-b"):
        assert role_call(owner_c, slug, "read_file", file_id="loose-two")["isError"] is False
    # Each role's own files are still its own.
    error_text(role_call(owner_c, "folder-a", "read_file", file_id="proj-notes"))
    error_text(role_call(owner_c, "folder-b", "read_file", file_id="loose-doc"))
    # Off the allowlist, it is gone from every role too.
    assert post(owner_c, "/revoke", file_id="loose-two").status_code == 303
    error_text(role_call(owner_c, "folder-a", "read_file", file_id="loose-two"))
    # Something never allowed cannot be marked.
    audience(owner_c, "everyone", "priv-secret")
    error_text(role_call(owner_c, "folder-a", "read_file", file_id="priv-secret"))


def test_a_shared_item_is_used_at_the_roles_own_level(owner_c) -> None:
    save_role(owner_c, "Reader", "viewer", "loose-doc")
    save_role(owner_c, "Writer", "editor", "loose-doc")
    audience(owner_c, "everyone", "proj")
    denied = role_call(owner_c, "reader", "create_doc", title="x", parent_id="proj")
    assert "Permission denied" in error_text(denied)
    made = role_call(owner_c, "writer", "create_doc", title="Plan", parent_id="proj")
    assert made["isError"] is False


def test_chosen_roles_and_no_role_through_the_page(owner_c) -> None:
    save_role(owner_c, "Folder A", "viewer", "loose-doc")
    save_role(owner_c, "Folder B", "viewer", "proj")
    _c, tokens = role_connect(owner_c, "folder-a")
    token = tokens["access_token"]
    audience(owner_c, "everyone", "loose-two")
    assert call_at(owner_c, "folder-a", token, "read_file", file_id="loose-two")["isError"] is False
    # Only Folder B: the connected Folder A assistant loses it on its next call.
    assert audience(owner_c, "roles", "loose-two", roles=("folder-b",)).status_code == 303
    error_text(call_at(owner_c, "folder-a", token, "read_file", file_id="loose-two"))
    assert role_call(owner_c, "folder-b", "read_file", file_id="loose-two")["isError"] is False
    audience(owner_c, "none", "loose-two", "loose-doc")
    for slug in ("folder-a", "folder-b"):
        error_text(role_call(owner_c, slug, "read_file", file_id="loose-two"))
    error_text(call_at(owner_c, "folder-a", token, "read_file", file_id="loose-doc"))
    # An assistant with no role is never affected.
    assert mcp_call(owner_c, "read_file", file_id="loose-two")["isError"] is False
    # Refusals change nothing.
    audience(owner_c, "roles", "proj")
    audience(owner_c, "roles", "proj", roles=("ghost",))
    assert role_call(owner_c, "folder-b", "read_file", file_id="proj-notes")["isError"] is False


def test_the_allowed_page_shows_who_can_use_each_item(owner_c) -> None:
    plain = owner_c.get(ALLOWED).text
    assert "Who can use it" not in plain and "audience_everyone" not in plain
    save_role(owner_c, "Folder A", "viewer", "loose-doc")
    audience(owner_c, "everyone", "proj")
    page = owner_c.get(ALLOWED).text
    assert 'id="audience-lead"' in page and "Who can use it" in page
    assert 'id="audience-mail-note"' not in page
    for value in ("audience_everyone", "audience_roles", "audience_none"):
        assert f'value="{value}"' in page
    assert 'name="role" value="folder-a"' in page
    assert page.count(">Every assistant</span>") == 1
    assert '<span class="pill">Folder A</span>' in page
    assert '<span class="muted">Assistants with your whole list</span>' in page
    settings = owner_c.get("/connections").text
    assert 'id="role-shared-folder-a"' in settings and "plus 1 for" in settings


def test_the_other_filter_includes_an_item_with_no_type(owner_c, world, p2_app) -> None:
    """ "Other" is every type the named filters do not cover. An item stored without a
    type (an older record, or Drive leaving mimeType out) is one of them; before, it
    matched no type filter at all, so no filtered list could show or select it."""
    from tests.conftest import OWNER_EMAIL

    world.add("no-type", "Mystery item", "", ["proj"], b"?", owner=OWNER_EMAIL)
    assert post(owner_c, "/grant", file_id="no-type").status_code == 303
    from tests.test_multi_user import as_actor

    with as_actor(OWNER_EMAIL):
        entry = p2_app.state.dashboard.allowlist.get("no-type")
    assert entry is not None and entry.mime_type == ""
    page = owner_c.get(f"{ALLOWED}&kind=other").text
    assert 'value="no-type"' in page
    assert 'value="proj"' not in page and 'value="loose-doc"' not in page
    for named in ("folder", "doc", "sheet", "slides", "pdf"):
        assert 'value="no-type"' not in owner_c.get(f"{ALLOWED}&kind={named}").text


def test_search_narrows_the_list_and_the_action_keeps_the_filter(owner_c) -> None:
    save_role(owner_c, "Folder A", "viewer", "loose-doc")
    audience(owner_c, "everyone", "proj")

    def shown(query: str) -> set[str]:
        page = owner_c.get(f"{ALLOWED}&{query}").text
        return {fid for fid in ("proj", "loose-doc", "loose-two") if f'value="{fid}"' in page}

    assert shown("q=MEMO") == {"loose-doc", "loose-two"}
    assert shown("kind=folder") == {"proj"}
    assert shown("kind=doc") == {"loose-doc", "loose-two"}
    assert shown("who=everyone") == {"proj"}
    assert shown("who=folder-a") == {"loose-doc"}
    assert shown("who=none") == {"loose-two"}
    assert shown("q=memo&who=none") == {"loose-two"}
    # A filter that means nothing is ignored, not an empty list.
    assert shown("who=ghost&kind=zip") == {"proj", "loose-doc", "loose-two"}
    page = owner_c.get(f"{ALLOWED}&q=memo").text
    assert 'id="allowed-shown"' in page and "Showing 2 of 3" in page
    # The bar sends the person back to the same filtered list.
    assert 'name="next" value="/files?tab=allowed&amp;q=memo"' in page
    none = owner_c.get(f"{ALLOWED}&q=zzzz").text
    assert 'id="allowed-no-match"' in none
    # With a short list and no filter there is no search form.
    assert 'id="allowed-filter"' not in owner_c.get(ALLOWED).text
