"""Regressions from the 2026-12 audit, server side.

S1: deleting an app's switches record (oauth:features:<grant>) turned the parts its owner
had switched off back on. A grant now says its switches were written down, and from then
on a missing record turns every part off.
"""

import json

import pytest

from scoped_drive_mcp.mcp_oauth import GRANTS_KEY, _features_key
from tests.conftest import OWNER_EMAIL
from tests.test_multi_user import _mcp
from tests.test_peer_edit import setup  # noqa: F401

EVE = "eve@example.com"


def _grant(app):
    oauth = app.state.dashboard.mcp_oauth
    (grant,) = oauth.list_grants(EVE)
    return oauth, grant


def test_a_new_grant_has_its_switches_written_down(setup) -> None:  # noqa: F811
    app, *_ = setup
    oauth, view = _grant(app)
    assert oauth._grant(view.id).features_saved
    assert oauth.store.get(_features_key(view.id)) is not None


def test_deleting_the_switches_record_turns_every_part_off(setup) -> None:  # noqa: F811
    app, _owner, eve, _carol = setup
    c, token = eve
    oauth, view = _grant(app)
    assert oauth.set_features(view.id, EVE, {"mailbox": False, "shared": False})
    assert _mcp(c, token, "list_shared_with_me")["isError"]
    oauth.store.delete(_features_key(view.id))
    assert not any(oauth.features_of(view.id).values())
    refused = _mcp(c, token, "list_shared_with_me")
    assert refused["isError"] and "switched off" in refused["content"][0]["text"]
    (listed,) = oauth.list_grants(EVE)
    assert not any(listed.features.values())


def _make_legacy(oauth, grant_id: str) -> None:
    """A grant from before the switches existed: no flag and no record."""
    raw = json.loads(oauth.store.hget(GRANTS_KEY, grant_id))
    raw.pop("features_saved", None)
    oauth.store.hset(GRANTS_KEY, grant_id, json.dumps(raw, separators=(",", ":")))
    oauth.store.delete(_features_key(grant_id))


def test_an_app_from_before_the_switches_keeps_its_defaults(setup) -> None:  # noqa: F811
    app, _owner, eve, _carol = setup
    c, token = eve
    oauth, view = _grant(app)
    _make_legacy(oauth, view.id)
    assert oauth.features_of(view.id)["shared"] is True
    assert _mcp(c, token, "list_shared_with_me")["isError"] is False


def test_choosing_switches_marks_an_old_grant(setup) -> None:  # noqa: F811
    app, *_ = setup
    oauth, view = _grant(app)
    _make_legacy(oauth, view.id)
    assert oauth.set_features(view.id, EVE, {"mailbox": True, "shared": False})
    assert oauth._grant(view.id).features_saved
    oauth.store.delete(_features_key(view.id))
    assert not any(oauth.features_of(view.id).values())


def test_pinning_old_grants_writes_their_switches_down(setup) -> None:  # noqa: F811
    app, *_ = setup
    oauth, view = _grant(app)
    _make_legacy(oauth, view.id)
    _changed, failed = oauth.pin_legacy_roles()
    assert failed == 0
    assert oauth._grant(view.id).features_saved
    assert oauth.features_of(view.id)["shared"] is True  # as it stood
    oauth.store.delete(_features_key(view.id))
    assert not any(oauth.features_of(view.id).values())


# ---- S2: a saved webhook key stays on its own URL ----------------------------------------

HOOK_URL = "https://api2.cursor.sh/automations/webhook/abc"
KEY = "sk_live_test_key_1234"


def _box(app):
    from tests.test_wake import _settings

    box = app.state.mailbox
    box.wake = _settings([])
    box.set_webhook(OWNER_EMAIL, HOOK_URL, sender_key=KEY, app="")
    return box


@pytest.mark.parametrize("scheme", ["bearer", "bearer_and_x_automation_key"])
def test_a_saved_key_is_not_carried_to_another_path(app, scheme) -> None:  # noqa: F811
    from scoped_drive_mcp.bridge import MailboxError

    box = _box(app)
    with pytest.raises(MailboxError) as exc:
        box.set_webhook(
            OWNER_EMAIL, "https://api2.cursor.sh/automations/webhook/evil",
            auth_scheme=scheme, app="",
        )  # fmt: skip
    assert exc.value.payload()["error"] == "secret_required"
    assert box.get_webhook(OWNER_EMAIL, "")["url"] == HOOK_URL


def test_the_same_url_keeps_its_key(app) -> None:  # noqa: F811
    box = _box(app)
    kept = box.set_webhook(OWNER_EMAIL, HOOK_URL, enabled=False, app="")
    assert kept["secret_hint"] == "1234" and kept["enabled"] is False


def test_set_webhook_does_not_show_the_assistant_its_url_or_key(app) -> None:  # noqa: F811
    from tests.dash import client, mcp_call

    _box(app)
    out = mcp_call(client(app), "set_webhook", role="editor", url=HOOK_URL)
    shown = out["structuredContent"]
    assert shown["configured"] is True
    assert "url" not in shown and "secret_hint" not in shown
