"""Live alerts for X (Twitter): new follows, likes, and replies/mentions.

Uses official X API v2 endpoints compatible with serverless Vercel deployments via the
`/internal/sweep` cron (and on-demand refresh from the dashboard or MCP):
- `GET /2/users/{id}/mentions` (with `since_id`) for new replies & mentions (`tweet.read`).
- `GET /2/users/{id}/followers` for new followers (`follows.read`).
- `GET /2/tweets/{id}/liking_users` on recent own posts for new likes (`like.read`).

X's `/2/activity/stream` requires a persistent streaming connection with an Enterprise
app-only bearer token, which does not fit serverless request lifetimes; polling with
`since_id` and bounded seen-sets works reliably on Vercel and standard OAuth 2.0 user tokens.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import asdict, dataclass
from typing import Any

from .store import TWITTER_ALERTS_KEY, TWITTER_ALERTS_STATE_KEY, KeyValueStore, utc_now
from .twitter_client import (
    FOLLOWS_READ_SCOPE,
    LIKE_READ_SCOPE,
    TwitterApi,
    TwitterApiError,
    TwitterForbiddenError,
    TwitterNotFoundError,
    has_scope,
    post_text,
    post_url,
    users_by_id,
)

ALERT_FOLLOW = "follow"
ALERT_LIKE = "like"
ALERT_MENTION = "mention"
ALERT_REPLY = "reply"
ALERT_KINDS = frozenset({ALERT_FOLLOW, ALERT_LIKE, ALERT_MENTION, ALERT_REPLY})

MAX_ALERTS = 200
MAX_SEEN_IDS = 500
RECENT_POSTS_FOR_LIKES = 5


@dataclass(frozen=True)
class TwitterAlert:
    id: str
    kind: str  # follow | like | mention | reply
    created_at: str
    actor_id: str
    actor_username: str
    actor_name: str
    summary: str
    post_id: str | None = None
    post_url: str | None = None
    text: str | None = None
    read: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TwitterAlert | None:
        if not isinstance(raw, dict):
            return None
        alert_id = raw.get("id")
        kind = raw.get("kind")
        created_at = raw.get("created_at")
        if (
            not isinstance(alert_id, str)
            or not alert_id
            or kind not in ALERT_KINDS
            or not isinstance(created_at, str)
        ):
            return None
        return cls(
            id=alert_id,
            kind=kind,
            created_at=created_at,
            actor_id=str(raw.get("actor_id") or "")[:40],
            actor_username=str(raw.get("actor_username") or "")[:60],
            actor_name=str(raw.get("actor_name") or "")[:120],
            summary=str(raw.get("summary") or "")[:300],
            post_id=raw.get("post_id") if isinstance(raw.get("post_id"), str) else None,
            post_url=raw.get("post_url") if isinstance(raw.get("post_url"), str) else None,
            text=raw.get("text") if isinstance(raw.get("text"), str) else None,
            read=bool(raw.get("read")),
        )


class AlertStore:
    """Per-person store of X live alerts and polling watermarks."""

    def __init__(
        self,
        store: KeyValueStore,
        key: str = TWITTER_ALERTS_KEY,
        state_key: str = TWITTER_ALERTS_STATE_KEY,
    ) -> None:
        self.store = store
        self.key = key
        self.state_key = state_key

    def state(self) -> dict[str, Any]:
        raw = self.store.get(self.state_key)
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def save_state(self, state: dict[str, Any]) -> None:
        self.store.set(self.state_key, json.dumps(state))

    def add(self, alert: TwitterAlert) -> None:
        self.store.hset(self.key, alert.id, json.dumps(alert.to_dict()))
        self._prune()

    def _prune(self) -> None:
        items = self.list(limit=MAX_ALERTS + 50)
        if len(items) <= MAX_ALERTS:
            return
        for victim in items[MAX_ALERTS:]:
            self.store.hdel(self.key, victim.id)

    def list(
        self,
        *,
        kind: str | None = None,
        unread_only: bool = False,
        limit: int = 50,
    ) -> list[TwitterAlert]:
        out: list[TwitterAlert] = []
        for raw in self.store.hgetall(self.key).values():
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            alert = TwitterAlert.from_dict(data)
            if alert is None:
                continue
            if kind and kind in ALERT_KINDS and alert.kind != kind:
                continue
            if unread_only and alert.read:
                continue
            out.append(alert)
        out.sort(key=lambda a: a.created_at, reverse=True)
        return out[: max(1, min(limit, MAX_ALERTS))]

    def unread_count(self) -> int:
        return len(self.list(unread_only=True, limit=MAX_ALERTS))

    def mark_all_read(self) -> int:
        changed = 0
        for alert in self.list(unread_only=True, limit=MAX_ALERTS):
            updated = TwitterAlert(
                id=alert.id,
                kind=alert.kind,
                created_at=alert.created_at,
                actor_id=alert.actor_id,
                actor_username=alert.actor_username,
                actor_name=alert.actor_name,
                summary=alert.summary,
                post_id=alert.post_id,
                post_url=alert.post_url,
                text=alert.text,
                read=True,
            )
            self.store.hset(self.key, alert.id, json.dumps(updated.to_dict()))
            changed += 1
        return changed

    def clear(self) -> int:
        keys = list(self.store.hgetall(self.key))
        for k in keys:
            self.store.hdel(self.key, k)
        self.store.delete(self.state_key)
        return len(keys)


def _is_reply(post: dict[str, Any]) -> bool:
    refs = post.get("referenced_tweets")
    if not isinstance(refs, list):
        return False
    return any(isinstance(r, dict) and r.get("type") == "replied_to" for r in refs)


def poll_account_alerts(
    api: TwitterApi,
    alerts: AlertStore,
    record: dict[str, str],
) -> dict[str, Any]:
    """Poll X API v2 for new mentions/replies, followers, and likes for `record`.

    Gracefully skips followers/likes if the stored token lacks `follows.read` or
    `like.read` or if the API plan returns 403, recording notes so the UI can explain.
    """
    user_id = record.get("user_id") or ""
    username = record.get("username") or ""
    if not user_id:
        return {"new_count": 0, "notes": ["Missing X user id."]}

    state = alerts.state()
    new_count = 0
    notes: list[str] = []

    # 1. Mentions & replies (GET /2/users/{id}/mentions with since_id)
    mentions_since = state.get("mentions_since_id")
    try:
        page = api.user_mentions(
            user_id,
            max_results=20,
            since_id=mentions_since if isinstance(mentions_since, str) and mentions_since else None,
        )
        users = users_by_id(page)
        posts = page.get("data") if isinstance(page.get("data"), list) else []
        newest_id = mentions_since if isinstance(mentions_since, str) else ""
        for post in posts:
            if not isinstance(post, dict) or not isinstance(post.get("id"), str):
                continue
            pid = post["id"]
            if not newest_id or (
                pid.isdigit() and newest_id.isdigit() and int(pid) > int(newest_id)
            ):
                newest_id = pid
            author_id = str(post.get("author_id") or "")
            if author_id == user_id:
                continue
            author = users.get(author_id) or {}
            handle = str(author.get("username") or author_id)
            name = str(author.get("name") or handle)
            is_rep = _is_reply(post)
            kind = ALERT_REPLY if is_rep else ALERT_MENTION
            body = post_text(post)[:280]
            alerts.add(
                TwitterAlert(
                    id=f"al_m_{pid}",
                    kind=kind,
                    created_at=str(post.get("created_at") or utc_now()),
                    actor_id=author_id,
                    actor_username=handle,
                    actor_name=name,
                    summary=f"@{handle} {'replied to you' if is_rep else 'mentioned you'}",
                    post_id=pid,
                    post_url=post_url(handle, pid),
                    text=body,
                )
            )
            new_count += 1
        if newest_id:
            state["mentions_since_id"] = newest_id
    except (TwitterForbiddenError, TwitterNotFoundError):
        notes.append("Mentions unavailable on this X API plan.")
    except TwitterApiError:
        notes.append("Could not fetch mentions right now.")

    # 2. Followers (GET /2/users/{id}/followers — requires follows.read)
    if has_scope(record, FOLLOWS_READ_SCOPE):
        try:
            page = api.user_followers(user_id, max_results=50)
            followers = page.get("data") if isinstance(page.get("data"), list) else []
            seen_followers: list[str] = list(state.get("seen_followers") or [])
            seen_set = set(seen_followers)
            seeded = bool(state.get("followers_seeded"))
            for follower in followers:
                if not isinstance(follower, dict) or not isinstance(follower.get("id"), str):
                    continue
                fid = follower["id"]
                if fid in seen_set:
                    continue
                seen_set.add(fid)
                seen_followers.append(fid)
                if seeded:
                    handle = str(follower.get("username") or fid)
                    name = str(follower.get("name") or handle)
                    alerts.add(
                        TwitterAlert(
                            id=f"al_f_{fid}_{secrets.token_hex(3)}",
                            kind=ALERT_FOLLOW,
                            created_at=utc_now(),
                            actor_id=fid,
                            actor_username=handle,
                            actor_name=name,
                            summary=f"@{handle} followed you",
                        )
                    )
                    new_count += 1
            state["seen_followers"] = seen_followers[-MAX_SEEN_IDS:]
            state["followers_seeded"] = True
        except (TwitterForbiddenError, TwitterNotFoundError):
            notes.append("Follower alerts unavailable on this X API plan.")
        except TwitterApiError:
            notes.append("Could not fetch followers right now.")
    else:
        notes.append("Reconnect X to grant follows.read for new follower alerts.")

    # 3. Likes on recent own posts (GET /2/tweets/{id}/liking_users — requires like.read)
    if has_scope(record, LIKE_READ_SCOPE):
        try:
            own_page = api.user_posts(user_id, max_results=RECENT_POSTS_FOR_LIKES)
            own_posts = own_page.get("data") if isinstance(own_page.get("data"), list) else []
            seen_likes: list[str] = list(state.get("seen_likes") or [])
            seen_like_set = set(seen_likes)
            likes_seeded = bool(state.get("likes_seeded"))
            for post in own_posts[:RECENT_POSTS_FOR_LIKES]:
                if not isinstance(post, dict) or not isinstance(post.get("id"), str):
                    continue
                pid = post["id"]
                try:
                    likers_page = api.post_liking_users(pid, max_results=50)
                except (TwitterForbiddenError, TwitterNotFoundError):
                    notes.append("Like alerts unavailable on this X API plan.")
                    break
                likers = (
                    likers_page.get("data") if isinstance(likers_page.get("data"), list) else []
                )
                snippet = post_text(post)[:100]
                for liker in likers:
                    if not isinstance(liker, dict) or not isinstance(liker.get("id"), str):
                        continue
                    lid = liker["id"]
                    pair = f"{pid}:{lid}"
                    if pair in seen_like_set:
                        continue
                    seen_like_set.add(pair)
                    seen_likes.append(pair)
                    if likes_seeded and lid != user_id:
                        handle = str(liker.get("username") or lid)
                        name = str(liker.get("name") or handle)
                        alerts.add(
                            TwitterAlert(
                                id=f"al_l_{pid}_{lid}",
                                kind=ALERT_LIKE,
                                created_at=utc_now(),
                                actor_id=lid,
                                actor_username=handle,
                                actor_name=name,
                                summary=f"@{handle} liked your post",
                                post_id=pid,
                                post_url=post_url(username, pid),
                                text=snippet,
                            )
                        )
                        new_count += 1
            state["seen_likes"] = seen_likes[-MAX_SEEN_IDS:]
            state["likes_seeded"] = True
        except (TwitterForbiddenError, TwitterNotFoundError):
            notes.append("Could not inspect recent posts for likes on this X API plan.")
        except TwitterApiError:
            notes.append("Could not fetch likes right now.")
    else:
        notes.append("Reconnect X to grant like.read for new like alerts.")

    state["last_polled_at"] = utc_now()
    alerts.save_state(state)
    return {"new_count": new_count, "last_polled_at": state["last_polled_at"], "notes": notes}
