"""Draft-then-approve posting queue for X (Twitter).

Assistants (via MCP), configured feeds, and the person themselves create post or reply
drafts here. Nothing is posted to X until the person explicitly approves a draft in the
dashboard (or a feed source has explicit per-source auto-approve opted in).
"""

from __future__ import annotations

import json
import secrets
from dataclasses import asdict, dataclass
from typing import Any

from .store import TWITTER_DRAFTS_KEY, KeyValueStore, utc_now

DRAFT_PENDING = "pending"
DRAFT_PUBLISHED = "published"
DRAFT_DISCARDED = "discarded"
DRAFT_FAILED = "failed"
DRAFT_STATUSES = frozenset({DRAFT_PENDING, DRAFT_PUBLISHED, DRAFT_DISCARDED, DRAFT_FAILED})

MAX_DRAFTS = 200
MAX_DRAFT_CHARS = 280


@dataclass(frozen=True)
class TwitterDraft:
    id: str
    text: str
    reply_to: str | None
    status: str
    created_at: str
    created_by: str
    source: str = "assistant"  # assistant | dashboard | feed
    updated_at: str | None = None
    published_at: str | None = None
    post_id: str | None = None
    post_url: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TwitterDraft | None:
        if not isinstance(raw, dict):
            return None
        draft_id = raw.get("id")
        text = raw.get("text")
        status = raw.get("status")
        created_at = raw.get("created_at")
        if (
            not isinstance(draft_id, str)
            or not draft_id
            or not isinstance(text, str)
            or status not in DRAFT_STATUSES
            or not isinstance(created_at, str)
        ):
            return None
        reply_to = raw.get("reply_to")
        return cls(
            id=draft_id,
            text=text,
            reply_to=reply_to if isinstance(reply_to, str) and reply_to else None,
            status=status,
            created_at=created_at,
            created_by=str(raw.get("created_by") or "assistant")[:120],
            source=str(raw.get("source") or "assistant")[:40],
            updated_at=raw.get("updated_at") if isinstance(raw.get("updated_at"), str) else None,
            published_at=(
                raw.get("published_at") if isinstance(raw.get("published_at"), str) else None
            ),
            post_id=raw.get("post_id") if isinstance(raw.get("post_id"), str) else None,
            post_url=raw.get("post_url") if isinstance(raw.get("post_url"), str) else None,
            error=raw.get("error") if isinstance(raw.get("error"), str) else None,
        )


class DraftQueue:
    """Per-person queue of X post/reply drafts stored in a KeyValueStore hash."""

    def __init__(self, store: KeyValueStore, key: str = TWITTER_DRAFTS_KEY) -> None:
        self.store = store
        self.key = key

    def _save(self, draft: TwitterDraft) -> None:
        self.store.hset(self.key, draft.id, json.dumps(draft.to_dict()))
        self._prune()

    def _prune(self) -> None:
        all_drafts = self.list(status="all")
        if len(all_drafts) <= MAX_DRAFTS:
            return
        # Drop oldest non-pending drafts first so pending drafts are never silently lost.
        settled = [d for d in reversed(all_drafts) if d.status != DRAFT_PENDING]
        excess = len(all_drafts) - MAX_DRAFTS
        for victim in settled[:excess]:
            self.store.hdel(self.key, victim.id)

    def create(
        self,
        text: str,
        *,
        reply_to: str | None = None,
        created_by: str = "assistant",
        source: str = "assistant",
    ) -> TwitterDraft:
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("Draft text must not be empty.")
        if len(cleaned) > MAX_DRAFT_CHARS:
            raise ValueError(f"Draft text is too long (at most {MAX_DRAFT_CHARS} characters).")
        draft = TwitterDraft(
            id=f"dr_{secrets.token_urlsafe(9)}",
            text=cleaned,
            reply_to=reply_to,
            status=DRAFT_PENDING,
            created_at=utc_now(),
            created_by=created_by[:120],
            source=source[:40],
        )
        self._save(draft)
        return draft

    def get(self, draft_id: str) -> TwitterDraft | None:
        if not isinstance(draft_id, str) or not draft_id:
            return None
        raw = self.store.hget(self.key, draft_id)
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return TwitterDraft.from_dict(data)

    def list(self, *, status: str = DRAFT_PENDING) -> list[TwitterDraft]:
        out: list[TwitterDraft] = []
        for raw in self.store.hgetall(self.key).values():
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            draft = TwitterDraft.from_dict(data)
            if draft is None:
                continue
            if status == "all" or draft.status == status:
                out.append(draft)
        out.sort(key=lambda d: d.created_at, reverse=True)
        return out

    def pending_count(self) -> int:
        return len(self.list(status=DRAFT_PENDING))

    def edit(self, draft_id: str, text: str) -> TwitterDraft | None:
        draft = self.get(draft_id)
        if draft is None or draft.status != DRAFT_PENDING:
            return None
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("Draft text must not be empty.")
        if len(cleaned) > MAX_DRAFT_CHARS:
            raise ValueError(f"Draft text is too long (at most {MAX_DRAFT_CHARS} characters).")
        updated = TwitterDraft(
            id=draft.id,
            text=cleaned,
            reply_to=draft.reply_to,
            status=DRAFT_PENDING,
            created_at=draft.created_at,
            created_by=draft.created_by,
            source=draft.source,
            updated_at=utc_now(),
        )
        self._save(updated)
        return updated

    def discard(self, draft_id: str) -> TwitterDraft | None:
        draft = self.get(draft_id)
        if draft is None or draft.status != DRAFT_PENDING:
            return None
        updated = TwitterDraft(
            id=draft.id,
            text=draft.text,
            reply_to=draft.reply_to,
            status=DRAFT_DISCARDED,
            created_at=draft.created_at,
            created_by=draft.created_by,
            source=draft.source,
            updated_at=utc_now(),
        )
        self._save(updated)
        return updated

    def mark_published(
        self, draft_id: str, *, post_id: str | None, post_url: str | None
    ) -> TwitterDraft | None:
        draft = self.get(draft_id)
        if draft is None:
            return None
        now = utc_now()
        updated = TwitterDraft(
            id=draft.id,
            text=draft.text,
            reply_to=draft.reply_to,
            status=DRAFT_PUBLISHED,
            created_at=draft.created_at,
            created_by=draft.created_by,
            source=draft.source,
            updated_at=now,
            published_at=now,
            post_id=post_id,
            post_url=post_url,
        )
        self._save(updated)
        return updated

    def mark_failed(self, draft_id: str, error: str) -> TwitterDraft | None:
        draft = self.get(draft_id)
        if draft is None:
            return None
        updated = TwitterDraft(
            id=draft.id,
            text=draft.text,
            reply_to=draft.reply_to,
            status=DRAFT_FAILED,
            created_at=draft.created_at,
            created_by=draft.created_by,
            source=draft.source,
            updated_at=utc_now(),
            error=error[:300],
        )
        self._save(updated)
        return updated

    def clear(self) -> int:
        keys = list(self.store.hgetall(self.key))
        for k in keys:
            self.store.hdel(self.key, k)
        return len(keys)
