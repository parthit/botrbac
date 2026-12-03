"""Regression from the 2026-12 audit (S1, X): deleting the person's choices of what
assistants may do on X turned reading and search back on. A connection now says its
choices were written down, and from then on a missing choice is off."""

from tests.conftest import OWNER_EMAIL
from tests.test_multi_user import as_actor
from tests.test_twitter import BOB, allowed, app, c, call, x, x_oauth  # noqa: F401


def _clear_actions(c) -> None:  # noqa: F811
    with as_actor(OWNER_EMAIL):
        c.app.state.dashboard.twitter.actions.clear()


def _timeline(c) -> dict:  # noqa: F811
    return call(c, "twitter_read_timeline", source=f"user:{BOB}")


def test_deleted_x_choices_turn_reading_off(allowed) -> None:  # noqa: F811
    assert "posts" in _timeline(allowed)["structuredContent"]
    _clear_actions(allowed)
    out = _timeline(allowed)
    assert out["isError"] and "twitter_action_off" in out["content"][0]["text"]


def test_a_connection_from_before_keeps_reading_on(allowed) -> None:  # noqa: F811
    ctx = allowed.app.state.dashboard
    with as_actor(OWNER_EMAIL):
        record = ctx.vault.twitter()
        # Saved as before this change: no mark that the choices were written down.
        ctx.vault.set_twitter(
            record["t"], record.get("r"), OWNER_EMAIL, float(record["exp"]),
            record["user_id"], record["username"], record.get("scp", ""),
        )  # fmt: skip
    _clear_actions(allowed)
    assert "posts" in _timeline(allowed)["structuredContent"]


def test_a_token_refresh_keeps_the_mark(allowed, x, x_oauth) -> None:  # noqa: F811
    x.tokens = set()  # X refuses the current token: the call refreshes it
    assert "posts" in _timeline(allowed)["structuredContent"]
    assert x_oauth.refreshed
    with as_actor(OWNER_EMAIL):
        assert allowed.app.state.dashboard.vault.twitter().get("acts") == "1"
    _clear_actions(allowed)
    assert _timeline(allowed)["isError"]
