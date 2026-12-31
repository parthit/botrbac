"""Hours: an assistant may use an item, a part or everything only at the times its owner set.
Outside them the call is refused with when to come back; nothing here falls open."""

import json
import re
from datetime import UTC, datetime

import pytest

from botrbac_server import hours as hours_module
from botrbac_server.auth import Principal
from botrbac_server.config import Role
from botrbac_server.hours import ALL, Hours, HoursError, Window, item, new_window
from botrbac_server.mcp_oauth import GRANTS_KEY, _hours_key
from botrbac_server.oauth_records import OAuthGrant
from botrbac_server.pages.hours import PART_WORDS
from botrbac_server.policy import (
    ADMIN_TOOLS,
    ATTACHMENT_READ,
    HOUR_PARTS,
    NOTION_WRITE_TOOLS,
    OutsideHoursError,
    PermissionDeniedError,
    check_permission,
    has_permission,
    may_call,
    may_call_now,
)
from tests.conftest import EVE, OWNER_EMAIL
from tests.dash import csrf
from tests.test_keys import (  # noqa: F401 (fixtures)
    add_key,
    api,
    app,
    app_token,
    c,
    keys_settings,
    ok,
    refused,
)
from tests.test_mcp_oauth import CLAUDE, call_tool, connect, tool_names

NY = "America/New_York"
FIVE = {"start": "05:00", "end": "05:05", "tz": NY}


def at(text: str) -> float:
    """The moment of a UTC time."""
    return datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp()


def window(what: str = ALL, start: str = "05:00", end: str = "05:05", tz: str = NY, **more):
    return Window("w1", what, start, end, tz, **more)


@pytest.fixture
def clock(monkeypatch):
    """The time every part of the server sees, as a UTC text."""

    class Clock:
        now = 0.0

        def set(self, text: str) -> None:
            self.now = at(text)

        def time(self) -> float:
            return self.now

    fake = Clock()
    monkeypatch.setattr(hours_module, "time", fake)
    monkeypatch.setattr("botrbac_server.pages.hours.time", fake)
    return fake


# ---- telling the time ----------------------------------------------------------------


def test_open_from_the_start_until_just_before_the_end() -> None:
    w = window()
    # New York is UTC-5 in January.
    assert not w.is_open(at("2027-01-05T09:59:59"))
    assert w.is_open(at("2027-01-05T10:00:00"))
    assert w.is_open(at("2027-01-05T10:04:59"))
    assert not w.is_open(at("2027-01-05T10:05:00"))
    assert w.next_open(at("2027-01-05T10:05:00")) == at("2027-01-06T10:00:00")
    # And UTC-4 in July: the same time on the clock there.
    assert w.is_open(at("2027-07-05T09:02:00")) and not w.is_open(at("2027-07-05T10:02:00"))


def test_past_midnight_belongs_to_the_day_it_starts_on() -> None:
    w = window(start="23:00", end="01:00", tz="UTC", days=(4,))  # Fridays
    assert w.is_open(at("2027-01-08T23:30:00")) and w.is_open(at("2027-01-09T00:59:00"))
    assert not w.is_open(at("2027-01-09T23:30:00")) and not w.is_open(at("2027-01-08T00:30:00"))
    assert w.next_open(at("2027-01-09T02:00:00")) == at("2027-01-15T23:00:00")


def test_a_clock_change_neither_skips_nor_repeats_an_opening() -> None:
    # 2027-03-14: 02:00 to 03:00 does not exist in New York. 2027-11-07: 01:00 to 02:00 twice.
    skipped = window(start="02:00", end="02:05")
    assert skipped.is_open(at("2027-03-14T07:02:00"))
    repeated = window(start="01:00", end="01:05")
    assert repeated.is_open(at("2027-11-07T05:02:00"))
    assert not repeated.is_open(at("2027-11-07T06:02:00"))


def test_one_day_only_never_opens_again() -> None:
    w = window(on="2027-01-05")
    assert w.next_open(at("2027-01-01T00:00:00")) == at("2027-01-05T10:00:00")
    assert w.is_open(at("2027-01-05T10:01:00"))
    closed = Hours((w,)).closed(ALL, at("2027-01-06T10:01:00"))
    assert closed is not None and closed.opens_at is None
    assert "does not open again" in closed.sentence()


def test_several_windows_add_up_and_other_things_are_untouched() -> None:
    both = Hours((window("keys"), window("keys", "17:00", "17:05")))
    assert both.closed("keys", at("2027-01-05T10:01:00")) is None
    assert both.closed("keys", at("2027-01-05T22:01:00")) is None
    closed = both.closed("keys", at("2027-01-05T12:00:00"))
    assert closed is not None and closed.opens_at == at("2027-01-05T22:00:00")
    assert both.closed("files", at("2027-01-05T12:00:00")) is None


@pytest.mark.parametrize(
    "form",
    [
        {"start": "5:00"},
        {"start": "24:00"},
        {"end": "05:00"},
        {"end": ""},
        {"tz": ""},
        {"tz": "Mars/Base"},
        {"tz": "../../etc/passwd"},
        {"tz": "America"},
        {"repeat": "sometimes"},
        {"repeat": "once", "on": ""},
        {"repeat": "once", "on": "2027-02-30"},
        {"repeat": "once", "on": "2026-12-31"},
        {"repeat": "once", "on": "0001-01-01"},
        {"repeat": "once", "on": "9999-12-31", "start": "23:00", "end": "01:00"},
        {"what": "Everything!"},
    ],
)
def test_a_form_that_does_not_say_a_time_is_refused(form) -> None:
    good = {"what": ALL, **FIVE, "repeat": "daily"}
    new_window(**good, now=at("2027-01-05T00:00:00"))
    with pytest.raises(HoursError):
        new_window(**{**good, **form}, now=at("2027-01-05T00:00:00"))


def test_an_unreadable_record_closes_everything() -> None:
    raw = Hours((window(),)).to_json()
    assert Hours.from_json(raw, True) == Hours((window(),))
    row = json.loads(raw)["windows"][0]
    for broken in (
        "",
        "null",
        "[]",
        "{}",
        '{"windows": 3}',
        json.dumps({"windows": [{**row, "tz": "Mars/Base"}]}),
        json.dumps({"windows": [{**row, "days": []}]}),
        json.dumps({"windows": [{**row, "days": [True]}]}),
        json.dumps({"windows": [{**row, "on": "soon"}]}),
        json.dumps({"windows": [row, {**row, "start": 5}]}),
    ):
        hours = Hours.from_json(broken, False)
        assert hours.unreadable and hours.closed("files", 0.0) is not None, broken
    # Never saved is any time; saved and now gone is closed.
    assert Hours.from_json(None, False).closed(ALL) is None
    assert Hours.from_json(None, True).closed(ALL) is not None
    with pytest.raises(HoursError):
        Hours(unreadable=True).adding(window())


# ---- the check every tool goes through -----------------------------------------------


def test_every_part_has_a_name_on_the_page() -> None:
    assert set(HOUR_PARTS) | {ALL} <= set(PART_WORDS)


def test_every_tool_is_in_a_part_that_can_have_hours() -> None:
    """A new tool that is in none would stay open while its part is closed."""
    covered = frozenset().union(*HOUR_PARTS.values())
    assert (ADMIN_TOOLS | NOTION_WRITE_TOOLS) - covered == {
        "list_allowed",
        "request_access",
        "check_access_request",
    }


def test_the_permission_check_refuses_outside_hours_and_still_lists(clock) -> None:
    clock.set("2027-01-05T12:00:00")
    who = Principal("t", Role.VIEWER, grant_id="g", hours=Hours((window("files"),)))
    assert may_call(who, "read_file") and not may_call_now(who, "read_file")
    with pytest.raises(OutsideHoursError):
        check_permission(who, "read_file")
    # Its level is said first: when it opens would not help.
    with pytest.raises(PermissionDeniedError) as exc:
        check_permission(who, "trash_file")
    assert not isinstance(exc.value, OutsideHoursError)
    check_permission(who, "check_messages")
    clock.set("2027-01-05T10:00:00")
    check_permission(who, "read_file")


def test_attachments_close_with_the_mailbox(clock) -> None:
    who = Principal("t", Role.VIEWER, grant_id="g", hours=Hours((window("mailbox"),)))
    clock.set("2027-01-05T10:01:00")
    assert has_permission(who, ATTACHMENT_READ)
    clock.set("2027-01-05T12:00:00")
    assert not has_permission(who, ATTACHMENT_READ) and may_call(who, "get_attachment")


# ---- from the dashboard to the call --------------------------------------------------


def grant_id(c, name: str) -> str:  # noqa: F811
    page = c.get("/connections").text
    return next(
        g for g, n in re.findall(r'<option value="([\w-]{22})">([^<]+)</option>', page) if n == name
    )


def add_hours(c, name: str, what: str, **form):  # noqa: F811
    data = {"grant_id": grant_id(c, name), "what": what, **FIVE, "repeat": "daily", **form}
    r = c.post("/hours/add", data={"csrf": csrf(c, "/connections"), **data})
    assert r.status_code == 303 and r.headers["location"] == "/connections#hours"
    return c.get("/connections").text


def test_one_assistant_uses_one_key_for_five_minutes_a_day(c, api, clock) -> None:  # noqa: F811
    """The case this is for: one bot, one account's key, 05:00 to 05:05."""
    clock.set("2027-01-05T09:00:00")
    key_id, other = add_key(c, name="LINK_KEY"), add_key(c, name="OTHER_KEY")
    bot, free = app_token(c), app_token(c, "editor")
    page = add_hours(c, "viewer app", item(key_id))
    assert "05:00–05:05, every day (America/New_York)" in page and "Closed" in page
    get = {"method": "GET", "path": "/customers"}

    # Before: refused with when it opens, nothing sent, and still listed so it can come back.
    said = refused(call_tool(c, bot, "keys_call", key_id=key_id, **get))
    assert (said["error"], said["retryable"]) == ("outside_hours", True)
    assert said["opens_at"] == "2027-01-05T10:00:00+00:00"
    refused(call_tool(c, bot, "keys_list_endpoints", key_id=key_id))
    refused(call_tool(c, bot, "keys_save_note", key_id=key_id, note="x"))
    assert api.requests == [] and "keys_call" in tool_names(c, bot)
    mine = {k["name"]: k for k in ok(call_tool(c, bot, "keys_list"))["keys"]}
    assert mine["LINK_KEY"]["open_now"] is False and "open_now" not in mine["OTHER_KEY"]
    # Its other key, and the other assistant, are as before.
    ok(call_tool(c, bot, "keys_call", key_id=other, **get))
    ok(call_tool(c, free, "keys_call", key_id=key_id, **get))
    assert len(api.requests) == 2

    clock.set("2027-01-05T10:00:00")
    ok(call_tool(c, bot, "keys_call", key_id=key_id, **get))
    clock.set("2027-01-05T10:05:00")
    said = refused(call_tool(c, bot, "keys_call", key_id=key_id, **get))
    assert said["opens_at"] == "2027-01-06T10:00:00+00:00"
    assert len(api.requests) == 3
    activity = c.get("/activity").text
    assert "outside the hours you set" in activity and "You set hours for viewer app" in activity


def test_a_vault_item_and_a_whole_part(c, clock) -> None:  # noqa: F811
    clock.set("2027-01-05T09:00:00")
    c.post(
        "/vault/add",
        data={"csrf": csrf(c, "/files?tab=vault"), "name": "PIN", "value": "s3cret-value"},
    )
    vault_id = re.search(r'id="vault-(vi_[^"]+)"', c.get("/files?tab=vault").text).group(1)
    _, granted = connect(
        c, CLAUDE, name="Reader", role="viewer", features_shown="vault", feature_vault="on"
    )
    token = granted["access_token"]
    add_hours(c, "Reader", item(vault_id))
    listed = ok(call_tool(c, token, "vault_list"))["items"]
    assert [(i["name"], i["open_now"]) for i in listed] == [("PIN", False)]
    read = {"item_id": vault_id, "reason": "test"}
    said = refused(call_tool(c, token, "vault_read", **read))
    assert said["error"] == "outside_hours" and said["opens_at"]
    assert "refused: outside the hours you set" in c.get("/files?tab=vault").text
    clock.set("2027-01-05T10:01:00")
    assert ok(call_tool(c, token, "vault_read", **read))["value"] == "s3cret-value"

    # The item is open and the part around it is not: both have to be.
    add_hours(c, "Reader", "vault", start="17:00", end="18:00")
    said = refused(call_tool(c, token, "vault_read", **read))
    assert said["opens_at"] == "2027-01-05T22:00:00+00:00"


def test_hours_and_a_number_of_reads_hold_together(c, clock) -> None:  # noqa: F811
    """A few times, and only in those minutes. A refused try uses up no read."""
    clock.set("2027-01-05T09:00:00")
    data = {"name": "CARD", "value": "s3cret-value", "max_reads": "2"}
    c.post("/vault/add", data={"csrf": csrf(c, "/files?tab=vault"), **data})
    vault_id = re.search(r'id="vault-(vi_[^"]+)"', c.get("/files?tab=vault").text).group(1)
    _, granted = connect(
        c, CLAUDE, name="Reader", role="viewer", features_shown="vault", feature_vault="on"
    )
    token = granted["access_token"]
    add_hours(c, "Reader", item(vault_id))
    read = {"item_id": vault_id, "reason": "test"}
    for _ in range(3):
        assert refused(call_tool(c, token, "vault_read", **read))["error"] == "outside_hours"
    clock.set("2027-01-05T10:01:00")
    assert ok(call_tool(c, token, "vault_read", **read))["reads_left"] == 1
    clock.set("2027-01-06T10:01:00")
    assert ok(call_tool(c, token, "vault_read", **read))["reads_left"] == 0
    said = refused(call_tool(c, token, "vault_read", **read))
    assert said["error"] == "vault_item_unavailable"


def test_closed_files_are_not_named_by_list_allowed_and_all_closes_it_too(c, clock) -> None:  # noqa: F811
    clock.set("2027-01-05T09:00:00")
    token = app_token(c)
    assert "google_drive" in ok(call_tool(c, token, "list_allowed"))["services"]
    add_hours(c, "viewer app", "files")
    said = ok(call_tool(c, token, "list_allowed"))
    assert "google_drive" not in said["services"]
    assert [h["for"] for h in said["closed_now"]] == ["files"]
    assert refused(call_tool(c, token, "list_folder"))["error"] == "outside_hours"
    add_hours(c, "viewer app", ALL)
    assert refused(call_tool(c, token, "list_allowed"))["error"] == "outside_hours"
    asked = call_tool(c, token, "request_access", description="budget", reason="test")
    assert refused(asked)["error"] == "outside_hours"


def test_the_page_says_what_is_still_off_and_removing_opens_it_again(c, clock) -> None:  # noqa: F811
    clock.set("2027-01-05T09:00:00")
    key_id = add_key(c)
    _, granted = connect(c, CLAUDE, name="No keys", role="viewer", features_shown="keys")
    page = add_hours(c, "No keys", item(key_id))
    grant = grant_id(c, "No keys")
    assert f'<a href="/connections#features-{grant}">API keys is off for it</a>' in page
    # Hours turn nothing on.
    clock.set("2027-01-05T10:01:00")
    assert refused(call_tool(c, granted["access_token"], "keys_list"))["error"] != "outside_hours"
    assert "at any time" in page  # what removing the last hours does
    assert "Those hours are already set." in add_hours(c, "No keys", item(key_id))
    window_id = re.search(r'name="window" value="([^"]+)"', page).group(1)
    data = {"csrf": csrf(c, "/connections"), "grant_id": grant, "window": window_id}
    assert c.post("/hours/remove", data=data).status_code == 303
    page = c.get("/connections").text
    assert "Removed hours of No keys" in page and 'id="hours-list"' not in page


def test_only_the_owners_own_assistants_and_things(c, app, clock) -> None:  # noqa: F811
    clock.set("2027-01-05T09:00:00")
    app_token(c)
    assert "Choose what the hours are for." in add_hours(c, "viewer app", "item:vi_" + "x" * 20)
    assert "Choose what the hours are for." in add_hours(c, "viewer app", "x_write")
    oauth = app.state.dashboard.mcp_oauth
    grant = grant_id(c, "viewer app")
    assert oauth.add_window(grant, EVE, window()) is False
    assert c.post("/hours/add", data={"grant_id": grant, "what": ALL}).status_code == 403


def test_a_deleted_or_changed_record_closes_and_disconnecting_drops_it(c, app, clock) -> None:  # noqa: F811
    clock.set("2027-01-05T10:01:00")
    token = app_token(c)
    add_hours(c, "viewer app", ALL)
    ok(call_tool(c, token, "list_allowed"))
    oauth = app.state.dashboard.mcp_oauth
    grant = grant_id(c, "viewer app")
    record = OAuthGrant.from_json(oauth.store.hget(GRANTS_KEY, grant))
    assert record.hours_saved is True
    # A token refresh rewrites the grant: the mark has to survive it.
    assert OAuthGrant.from_json(record.to_json()).hours_saved is True

    oauth.store.delete(_hours_key(grant))
    assert "can't be read" in refused(call_tool(c, token, "list_allowed"))["message"]
    assert f'id="hours-unreadable-{grant}"' in c.get("/connections").text
    assert "Clear them first" in add_hours(c, "viewer app", "files")
    data = {"csrf": csrf(c, "/connections"), "grant_id": grant}
    assert c.post("/hours/remove", data=data).status_code == 303
    ok(call_tool(c, token, "list_allowed"))

    assert oauth.standing(grant) is not None
    add_hours(c, "viewer app", "mailbox", start="17:00", end="18:00")
    assert oauth.standing(grant) is None  # links to files on messages
    assert oauth.revoke(grant, OWNER_EMAIL)
    assert oauth.store.get(_hours_key(grant)) is None
