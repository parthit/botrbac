"""Reading a long X post or article in parts, through the MCP tools."""

import pytest

from scoped_drive_mcp.server import build_app
from tests.conftest import OWNER_EMAIL, make_settings
from tests.dash import client, login, mcp_call
from tests.test_twitter import BOB, CAROL, FakeTwitter, FakeTwitterOAuth, allow, connect

LIMIT = 2000
POST = "7001"


@pytest.fixture
def x() -> FakeTwitter:
    return FakeTwitter()


@pytest.fixture
def c(world, memstore, oauth, x):
    """A person who connected X and allowed @bob, on a server with a small MAX_CHARS."""
    settings = make_settings(
        root_folder_id=None, allowlist_cache_ttl=0, max_chars=LIMIT, mcp_rate_limit=100_000
    )
    app = build_app(
        settings,
        world.as_user(OWNER_EMAIL),
        store=memstore,
        owner_drive_factory=lambda token: world.as_user(OWNER_EMAIL),
        oauth=oauth,
        twitter_api_factory=x.factory,
        twitter_oauth=FakeTwitterOAuth(x),
    )
    c = client(app)
    login(c)
    assert connect(c).status_code == 303
    assert allow(c, "@bob").status_code == 303
    return c


def ok(c, tool: str, **args) -> dict:
    result = mcp_call(c, tool, **args)
    assert not result.get("isError"), (tool, args, result)
    return result["structuredContent"]


def inside(answer: dict) -> str:
    """The text between the lines that mark it as untrusted."""
    return answer["content"].split("\n", 1)[1].rsplit("\n", 1)[0]


def the_rest(c, offset: int) -> list[str]:
    """Every further part, following next_offset from `offset`."""
    parts = []
    for _ in range(30):
        answer = ok(c, "twitter_read_post", post_id=POST, offset=offset)
        parts.append(inside(answer))
        if answer.get("next_offset") is None:
            return parts
        assert answer["next_offset"] > offset
        offset = answer["next_offset"]
    raise AssertionError("next_offset never ended")


def article(lines: int) -> str:
    return "\n".join(f"paragraph {i:04} of a long article about ducks" for i in range(lines))


def test_a_long_article_is_read_whole_in_parts(c, x) -> None:
    body = article(200)
    x.posts[POST] = {"id": POST, "author_id": BOB, "text": "long read",
                     "article": {"title": "Ducks", "plain_text": body}}  # fmt: skip
    first = ok(c, "twitter_read_post", post_id=POST)
    assert first["truncated"] is True and first.get("next_offset")
    parts = [inside(first), *the_rest(c, first["next_offset"])]
    assert body in "".join(parts)
    # In parts, not all at once (a short line of its own around a part would be fine).
    assert len(parts) > 2 and all(len(part) <= LIMIT + 100 for part in parts)
    # The next part is behind the same check as the first.
    x.posts["7002"] = {**x.posts[POST], "id": "7002", "author_id": CAROL}
    refused = mcp_call(c, "twitter_read_post", post_id="7002", offset=first["next_offset"])
    assert refused.get("isError") and "ducks" not in str(refused)


def test_a_cut_post_in_a_timeline_or_search_says_where_to_continue(c, x) -> None:
    body = article(100)
    x.posts = {POST: {"id": POST, "author_id": BOB, "text": "long read",
                      "article": {"title": "Ducks", "plain_text": body}}}  # fmt: skip
    for answer in (
        ok(c, "twitter_read_timeline", source=f"user:{BOB}"),
        ok(c, "twitter_search", query="ducks"),
    ):
        (entry,) = answer["posts"]
        assert entry["truncated"] is True and entry.get("next_offset")
        assert body in inside(answer) + "".join(the_rest(c, entry["next_offset"]))


def test_a_post_that_fits_is_never_marked_as_cut(c, x) -> None:
    """Posts of every length around the limit: a next_offset always leads to more text."""
    post = {"id": POST, "author_id": BOB, "text": "d"}
    x.posts = {POST: post}
    around = len(ok(c, "twitter_read_timeline", source=f"user:{BOB}")["content"]) - 1
    marked = 0
    # From "fits even with the header and the marker lines counted" to "too long however
    # it is counted".
    for length in range(LIMIT - around - 2, LIMIT + 3):
        post["text"] = "d" * length
        (in_timeline,) = ok(c, "twitter_read_timeline", source=f"user:{BOB}")["posts"]
        (in_search,) = ok(c, "twitter_search", query="ducks")["posts"]
        alone = ok(c, "twitter_read_post", post_id=POST)
        for entry in (in_timeline, in_search, alone):
            if not (entry.get("truncated") or entry.get("next_offset")):
                continue
            marked += 1
            offset = entry.get("next_offset")
            assert offset, f"marked as cut, with nowhere to continue: {entry}"
            rest = ok(c, "twitter_read_post", post_id=POST, offset=offset)
            assert inside(rest) != "", (
                f"a post of {length} characters is marked as cut at {offset}, "
                f"and nothing follows: {rest}"
            )
    assert marked
