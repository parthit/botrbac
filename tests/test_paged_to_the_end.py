"""Everything a tool gives in parts is read to the end: every part, once, in order, and the
last one says it is the last. An offset that counted the wrong thing, a cursor that skipped an
item, a list cut short without a word: each has been a bug here, in a different tool.

The tools are found by their parameters, so a new one that pages must be added to WALKS.
"""

import base64
import json
import re
import sys
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from tests import (
    test_drops,
    test_gmail,
    test_google_calendar,
    test_notion,
    test_onedrive,
    test_outlook,
    test_twitter,
)
from tests.conftest import OffLoopStore
from tests.dash import csrf
from tests.everything import World, build
from tests.fences import inside

CONTINUE = ("page_token", "cursor", "offset", "byte_offset")
AT_MOST = ("max_results", "limit")

MANY = 27


# Not one byte or one character of its own width to a mark: a cut that counted bytes for
# characters, or fell inside one, loses or repeats a mark.
def lines(many: int) -> str:
    return "".join(f"[{n:05d}] é 漢 🙂 \n" for n in range(many))


LONG = lines(700)
HUGE = 60_000  # lines: more than the 1 MiB a call gives of a file


def mark(n: int) -> str:
    return f"[{n:05d}]"


Prepare = Callable[[World], dict[str, Any]]


def drive_folder(w: World) -> dict[str, Any]:
    w.fakes["drive"].add("many", "Many", "application/vnd.google-apps.folder", ["proj"],
                         owner="owner@example.com")  # fmt: skip
    for n in range(MANY):
        w.fakes["drive"].add(f"many-{n}", f"{mark(n)} walk.txt", "text/plain", ["many"], b"x",
                             owner="owner@example.com")  # fmt: skip
    return {"folder_id": "many", "max_results": 4}


def drive_search(w: World) -> dict[str, Any]:
    drive_folder(w)
    return {"query": "walk", "max_results": 4}


def drive_file(w: World) -> dict[str, Any]:
    w.fakes["drive"].add("long", "long.txt", "text/plain", ["proj"], LONG.encode(),
                         owner="owner@example.com")  # fmt: skip
    return {"file_id": "long"}


def drive_bytes(w: World) -> dict[str, Any]:
    w.fakes["drive"].add("long", "long.txt", "text/plain", ["proj"], lines(HUGE).encode(),
                         owner="owner@example.com")  # fmt: skip
    return {"file_id": "long"}


def handed_file(w: World) -> dict[str, Any]:
    drive_file(w)
    given = w.other("create_handoff", to="Grok Bot", title="t", brief="b", files=[{"id": "long"}])
    assert not given["isError"], given
    one = given["structuredContent"]["handoff_id"]
    w.call("get_handoff", handoff_id=one)
    return {"file_id": "long", "handoff_id": one}


def onedrive_folder(w: World) -> dict[str, Any]:
    fake = w.fakes["onedrive"]
    for n in range(MANY):
        key = f"D00D!9{n:02d}"
        fake.items[key] = test_onedrive.item(
            key, f"{mark(n)}.txt", test_onedrive.SUB, mime="text/plain"
        )
    return {"service": "onedrive", "folder_id": test_onedrive.SUB, "max_results": 4}


def onedrive_file(w: World) -> dict[str, Any]:
    w.fakes["onedrive"].content[test_onedrive.ESSAY] = LONG.encode()
    return {"service": "onedrive", "file_id": test_onedrive.ESSAY}


def notion_pages(w: World) -> dict[str, Any]:
    fake = w.fakes["notion"]
    for n in range(MANY):
        key = f"00000000-0000-0000-0000-0000000009{n:02d}"
        above = {"type": "page_id", "page_id": test_notion.TOP}
        fake.objects[key] = test_notion.page(key, f"{mark(n)} walk", above)
        fake.shared.add(key)
    return {"query": "walk", "max_results": 4}


def notion_page(w: World) -> dict[str, Any]:
    w.fakes["notion"].children[test_notion.TOP] = [
        test_notion.para(line, f"p{n}") for n, line in enumerate(LONG.splitlines())
    ]
    return {"page_id": test_notion.TOP}


def one_post(w: World) -> dict[str, Any]:
    w.fakes["twitter"].posts["1004"]["note_tweet"]["text"] = LONG
    return {"post_id": "1004"}


def many_posts(w: World) -> dict[str, Any]:
    for n in range(MANY):
        w.fakes["twitter"].posts[f"20{n:02d}"] = {
            "id": f"20{n:02d}", "author_id": test_twitter.BOB, "text": f"{mark(n)} walk",
            "created_at": "2026-11-27T10:00:00.000Z",
        }  # fmt: skip
    return {"source": "@bob", "max_results": 5}


def many_posts_found(w: World) -> dict[str, Any]:
    many_posts(w)
    return {"query": "walk", "max_results": 10}


def one_mail(w: World) -> dict[str, Any]:
    w.fakes["gmail"].messages["m1"] = test_gmail._message(
        "m1", [test_gmail.ASSISTANT], "Long", LONG
    )
    return {"message_id": "m1"}


def many_mails(w: World) -> dict[str, Any]:
    for n in range(MANY):
        w.fakes["gmail"].messages[f"w{n}"] = test_gmail._message(
            f"w{n}", [test_gmail.ASSISTANT], f"{mark(n)} walk", "walk", when=n
        )
    return {"query": "walk", "max_results": 4}


def one_event(w: World) -> dict[str, Any]:
    fake = w.fakes["google_calendar"]
    fake.add(test_google_calendar.MAIN, "long", "Long", description=LONG)
    return {"calendar_id": test_google_calendar.MAIN, "event_id": "long"}


def many_events(w: World) -> dict[str, Any]:
    for n in range(MANY):
        w.fakes["google_calendar"].add(test_google_calendar.MAIN, f"w{n}", f"{mark(n)} walk", day=n)
    return {"query": "walk", "max_results": 4}


def one_outlook_mail(w: World) -> dict[str, Any]:
    w.fakes["outlook"].messages["m1"] = test_outlook._message(
        "m1", test_outlook.ASSISTANT, "Long", LONG
    )
    return {"message_id": "m1"}


def many_outlook_mails(w: World) -> dict[str, Any]:
    for n in range(MANY):
        w.fakes["outlook"].messages[f"w{n}"] = test_outlook._message(
            f"w{n}", test_outlook.ASSISTANT, f"{mark(n)} walk", "walk", when=n % 28 + 1
        )
    return {"query": "walk", "max_results": 4}


def one_outlook_event(w: World) -> dict[str, Any]:
    event = w.fakes["outlook"].events[test_outlook.MAIN]["e1"]
    event["body"] = {"contentType": "text", "content": LONG}
    return {"calendar_id": test_outlook.MAIN, "event_id": "e1"}


def many_outlook_events(w: World) -> dict[str, Any]:
    fake = w.fakes["outlook"]
    for n in range(MANY):
        fake.events[test_outlook.MAIN][f"w{n}"] = test_outlook._event(
            f"w{n}", f"{mark(n)} walk", fake.soon
        )
    return {"query": "walk", "max_results": 4}


def _send(w: World, **extra: Any) -> None:
    """From the other assistant's side: the thread has both their messages."""
    for n in range(MANY):
        sent = w.call(
            "send_message", link_id=w.ids["link_id"], body=f"{mark(n)} walk", kind="note", **extra
        )
        assert not sent["isError"], sent


def inbox(w: World) -> dict[str, Any]:
    for n in range(MANY):
        sent = w.other("send_message", link_id=w.ids["link_id"], body=f"{mark(n)} walk")
        assert not sent["isError"], sent
    return {"limit": 4}


def thread(w: World) -> dict[str, Any]:
    _send(w, thread_id=w.ids["thread_id"])
    return {"thread_id": w.ids["thread_id"], "limit": 4}


def messages_found(w: World) -> dict[str, Any]:
    _send(w)
    return {"query": "walk", "limit": 4}


def drops(w: World) -> dict[str, Any]:
    for n in range(7):
        w.eve_call("send_file", to="owner@example.com", name=f"{mark(n)}.txt",
                   mime_type="text/plain", content_text="x")  # fmt: skip
    with test_drops.acting_as("owner@example.com"):
        for row in w.app.state.drops.received():
            path = f"/drops/{row['id']}/open"
            assert w.owner.post(path, data={"csrf": csrf(w.owner)}).status_code == 303
    return {"max_results": 2}


def attachment(w: World) -> dict[str, Any]:
    given = {"filename": "a.txt", "mime_type": "text/plain", "content_text": lines(HUGE)}
    sent = w.other("send_message", link_id=w.ids["link_id"], body="here", attachments=[given])
    assert not sent["isError"], sent
    kept = w.call("list_attachments", msg_id=sent["structuredContent"]["msg_id"])
    found = re.search(r'"attachment_id": "([^"]+)"', json.dumps(kept["structuredContent"]))
    assert found, kept
    return {"attachment_id": found[1]}


def plans(w: World) -> dict[str, Any]:
    for n in range(8):
        made = w.call("start_plan", link_id=w.ids["link_id"], title=f"{mark(n)} walk",
                      steps=[{"title": "x", "owner": "me"}])  # fmt: skip
        assert not made["isError"], made
    return {"limit": 3}


def tasks(w: World) -> dict[str, Any]:
    for n in range(MANY):
        w.call("send_message", link_id=w.ids["link_id"], body="do", kind="request",
               subject=f"{mark(n)} walk")  # fmt: skip
    return {"limit": 4}


# What each tool that gives a part at a time is given to read, and how many marks there are.
WALKS: list[tuple[str, Prepare, int]] = [
    ("list_folder", drive_folder, MANY),
    ("list_folder", onedrive_folder, MANY),
    ("search_files", drive_search, MANY),
    ("read_file", drive_file, 700),
    ("read_file", onedrive_file, 700),
    ("read_handoff_file", handed_file, 700),
    ("download_file", drive_bytes, HUGE),
    ("notion_search", notion_pages, MANY),
    ("notion_read_page", notion_page, 700),
    ("twitter_read_post", one_post, 700),
    ("gmail_read_message", one_mail, 700),
    ("google_calendar_read_event", one_event, 700),
    ("outlook_read_message", one_outlook_mail, 700),
    ("outlook_calendar_read_event", one_outlook_event, 700),
    ("list_inbox", inbox, MANY),
    ("get_thread", thread, MANY),
    ("get_attachment", attachment, HUGE),
    ("list_drops", drops, 7),
]
# A thread gives its newest part first, each part in reading order. Files people sent come
# newest first, and those of one second in the order they were stored.
ANY_ORDER = {"get_thread", "list_drops"}
# These have no way to go on. They must say that there was more.
CUT_SHORT: list[tuple[str, Prepare]] = [
    ("twitter_read_timeline", many_posts),
    ("twitter_search", many_posts_found),
    ("gmail_search", many_mails),
    ("google_calendar_list_events", many_events),
    ("outlook_search", many_outlook_mails),
    ("outlook_calendar_list_events", many_outlook_events),
    ("search_messages", messages_found),
    ("list_plans", plans),
    ("list_tasks", tasks),
]


@pytest.fixture
def world() -> Iterator[World]:
    yield build(OffLoopStore(), max_bytes=3_000_000)


def test_every_tool_that_gives_a_part_is_here(world: World) -> None:
    takes = {t["name"]: set(t["inputSchema"]["properties"]) for t in world.tools()}
    assert {name for name, has in takes.items() if has & set(CONTINUE)} == {w[0] for w in WALKS}
    only = {name for name, has in takes.items() if has & set(AT_MOST) and not has & set(CONTINUE)}
    assert only == {name for name, _ in CUT_SHORT}


def text_of(page: dict[str, Any]) -> bytes | str:
    if "content_base64" in page:
        return base64.b64decode(page["content_base64"])
    if isinstance(page.get("content"), str):
        return inside(page["content"]) if "<<<" in page["content"] else page["content"]
    return json.dumps(page, ensure_ascii=False)


@pytest.mark.parametrize(
    "tool, prepare, marks", WALKS, ids=lambda v: getattr(v, "__name__", str(v))
)
def test_it_is_all_there(world: World, tool: str, prepare: Prepare, marks: int) -> None:
    arguments = prepare(world)
    parts: list[bytes | str] = []
    more: dict[str, Any] = {}
    for _ in range(400):
        answer = world.call(tool, **arguments, **more)
        assert not answer["isError"], answer
        page = answer["structuredContent"]
        page.pop("unread_mail", None)
        parts.append(text_of(page))
        following = {
            name: page[f"next_{name}"] for name in CONTINUE if page.get(f"next_{name}") is not None
        }
        assert bool(following) == bool(page.get("truncated", following)), page
        if not following:
            break
        assert following != more, "the same part again"
        more = following
    else:
        raise AssertionError("it never ended")
    assert len(parts) > 1, "all of it came at once: give it more to read"
    whole = b"".join(p for p in parts if isinstance(p, bytes)).decode(errors="replace")
    whole += "".join(p for p in parts if isinstance(p, str))
    found = [int(n) for n in re.findall(r"\[(\d{5})\]", whole)]
    once = [n for i, n in enumerate(found) if i == 0 or n != found[i - 1]]
    assert len(once) == len(set(once)), "a part came twice"
    if tool not in ANY_ORDER:
        assert once in (sorted(once), sorted(once, reverse=True)), "out of order"
    assert set(once) >= set(range(marks)), sorted(set(range(marks)) - set(once))[:20]
    assert len(once) > 3
    assert "\ufffd" not in whole, "a character was cut in two"


@pytest.mark.parametrize("tool, prepare", CUT_SHORT, ids=lambda v: getattr(v, "__name__", str(v)))
def test_a_list_cut_short_says_so(world: World, tool: str, prepare: Prepare) -> None:
    answer = world.call(tool, **prepare(world))
    assert not answer["isError"], answer
    page = answer["structuredContent"]
    assert page.get("truncated") or page.get("has_more") or page.get("more"), page


OFFSETS = re.compile(r"_?MAX_(?!BYTE)\w*OFFSET")


def limits() -> dict[str, list[Any]]:
    """The modules that hold each limit on how far a listing goes."""
    held: dict[str, list[Any]] = {}
    for name, module in list(sys.modules.items()):
        if name.startswith("botrbac_server"):
            for limit in filter(OFFSETS.fullmatch, vars(module)):
                held.setdefault(limit, []).append(module)
    return held


@pytest.mark.parametrize("limit", sorted(limits()))
@pytest.mark.parametrize(
    "tool, prepare, marks", WALKS, ids=lambda v: getattr(v, "__name__", str(v))
)
def test_a_walk_that_reaches_a_limit_ends_well(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    prepare: Prepare,
    marks: int,
    limit: str,
) -> None:
    """How far a listing can be followed is limited. The last part says so: it does not hand
    out a token that the next call then refuses."""
    for module in limits()[limit]:
        monkeypatch.setattr(module, limit, 9)
    arguments = prepare(world)
    more: dict[str, Any] = {}
    for _ in range(400):
        answer = world.call(tool, **arguments, **more)
        assert not answer["isError"], f"after {more}: {answer['content'][0]['text'][:300]}"
        page = answer["structuredContent"]
        more = {n: page[f"next_{n}"] for n in CONTINUE if page.get(f"next_{n}") is not None}
        if not more:
            break
    assert not more
    assert not page.get("truncated") or page.get("note"), "it stops early and does not say why"
