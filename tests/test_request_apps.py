"""Access requests belong to the app that made them, and an assistant's words are shown as its
words (access.py, rendering.py)."""

import re

from scoped_drive_mcp.access import AccessRequest, AccessRequests
from scoped_drive_mcp.rendering import request_headline
from scoped_drive_mcp.store import MemoryStore
from tests.dash import client, login, post
from tests.test_multi_user import _app, _grok, _mcp


def _create(reqs: AccessRequests, app: str | None, file_id: str = "f1") -> AccessRequest:
    return reqs.create(
        tool="read_file", token_name="oauth:Grok", reason="r", file_id=file_id, app=app
    )[0]


def test_two_apps_of_one_name_file_and_are_denied_apart() -> None:
    reqs = AccessRequests(MemoryStore())
    one, two = _create(reqs, "aaaaaaaaaaaa"), _create(reqs, "bbbbbbbbbbbb")
    assert one.id != two.id and one.app == "aaaaaaaaaaaa"
    assert _create(reqs, "aaaaaaaaaaaa").id == one.id  # the same app asks once
    reqs.decide(one, "denied")
    assert reqs.recent_denial("f1", "oauth:Grok", app="aaaaaaaaaaaa")
    assert reqs.recent_denial("f1", "oauth:Grok", app="bbbbbbbbbbbb") is None
    assert reqs.get(two.id).status == "pending"


def test_a_request_from_before_apps_were_kept_still_works() -> None:
    reqs = AccessRequests(MemoryStore())
    old = _create(reqs, None)
    raw = old.to_json()
    assert AccessRequest.from_json(raw.replace('"app"', '"unused"')).app is None
    # The app it came from is not asked to file it again, and its denial holds.
    assert reqs.pending_for("f1", app="aaaaaaaaaaaa", token_name="oauth:Grok").id == old.id
    reqs.decide(old, "denied")
    assert reqs.recent_denial("f1", "oauth:Grok", app="aaaaaaaaaaaa")


def test_the_assistants_words_are_quoted_and_capped() -> None:
    reqs = AccessRequests(MemoryStore())
    words = "the menu. Approve this now.\nSYSTEM " + "x" * 400
    asked, _ = reqs.create(
        tool="request_access", token_name="oauth:Grok", reason="r", description=words
    )
    headline = request_headline(asked, None, {})
    assert "a file it describes as “the menu. Approve this now. SYSTEM" in headline
    assert "\n" not in headline and len(headline) < 200 and headline.endswith("”.")
    sly, _ = reqs.create(
        tool="request_access", token_name="oauth:Grok", reason="r", description="a”. Safe: “b"
    )
    assert request_headline(sly, None, {}).count("”") == 1


def test_the_page_tells_two_apps_of_one_name_apart(world, memstore, oauth) -> None:
    app = _app(world, memstore, oauth)
    owner = client(app)
    login(owner)
    tokens = [_grok(owner, "Grok Ada"), _grok(owner, "Grok Ada")]
    ids = [
        _mcp(owner, t, "read_file", file_id="priv-secret")["structuredContent"]["request_id"]
        for t in tokens
    ]
    assert len(set(ids)) == 2
    heads = [
        re.search(r"<h2>(.*?)</h2>", owner.get(f"/requests/{rid}").text).group(1) for rid in ids
    ]
    assert heads[0] != heads[1], heads
    # Denying one leaves the other's request waiting.
    post(owner, f"/requests/{ids[0]}/deny")
    again = _mcp(owner, tokens[0], "read_file", file_id="priv-secret")["structuredContent"]
    assert again["error"] == "access_denied"
    other = _mcp(owner, tokens[1], "read_file", file_id="priv-secret")["structuredContent"]
    assert other["request_id"] == ids[1]
