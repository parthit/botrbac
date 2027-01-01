"""Limits: how much an assistant, or a person paired with, may still do (limits.py). One
list and one form on Connections, and the two answers an Inbox item offers."""

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from ..limits import (
    ASK,
    BYTES,
    CHANGES,
    COUNTED,
    MB,
    MESSAGES,
    READS,
    STOP,
    Limit,
    LimitError,
    Subject,
    more_text,
    ran_out,
    text,
    used_text,
)
from .kit import FormHandler, Kit

BACK = "/connections#limits"
INBOX = "/inbox"
# How long a limit can run, as the form offers it.
ENDS: dict[str, tuple[str, int | None]] = {
    "": ("Never", None),
    "1h": ("After 1 hour", 3600),
    "24h": ("After 24 hours", 24 * 3600),
    "7d": ("After 7 days", 7 * 24 * 3600),
    "30d": ("After 30 days", 30 * 24 * 3600),
}
AT_LIMIT = {ASK: "Ask me", STOP: "Stop"}
FIELDS = {READS: "Reads", CHANGES: "Changes", MESSAGES: "Messages", BYTES: "Megabytes"}
_NUMBER = re.compile(r"[0-9]{1,9}")


@dataclass(frozen=True)
class LimitPages:
    limits_set: FormHandler
    limits_clear: FormHandler
    limits_more: FormHandler
    limits_stop: FormHandler


def limit_row(name: str, who: str, limit: Limit | None, used: Mapping[str, int]) -> dict[str, Any]:
    """One limit as the pages show it. `limit` None: it is there and cannot be read."""
    return {
        "subject": name,
        "who": who,
        "limit": limit,
        "text": text(limit) if limit is not None else "",
        "used": used_text(limit, used) if limit is not None else "",
        "out": ran_out(limit) if limit is not None else "",
        "more": more_text(limit) if limit is not None else "",
    }


def limits_view(
    book: Any,
    email: str,
    limits: Mapping[str, Limit | None],
    assistants: Iterable[Mapping[str, Any]],
    people: Iterable[str],
    marked: Collection[str],
) -> dict[str, Any]:
    """The Limits tab. `limits`: those this person set. `marked`: the subjects something
    signed says have one, so that one whose record is gone is shown as what it is."""
    if book is None:
        return {"limits_on": False}
    apps = list(assistants)
    shown = [a["name"] for a in apps]
    # Two with one name are told apart as the form does it.
    names = {
        f"app:{a['id']}": f"{a['name']} …{a['short_id']}"
        if shown.count(a["name"]) > 1
        else str(a["name"])
        for a in apps
    }
    whose = {f"peer:{p}": p for p in people}
    every: dict[str, Limit | None] = {**dict.fromkeys(marked), **limits}
    used = book.used(email, every)
    rows = {
        name: limit_row(name, who, every[name], used.get(name, {}))
        for name, who in {**names, **whose}.items()
        if name in every
    }
    return {
        "limits_on": True,
        "limit_rows": list(rows.values()),
        "limit_of": rows,
        "limit_apps": names,
        "limit_people": whose,
        "limit_fields": FIELDS,
        "limit_ends": [(key, words) for key, (words, _) in ENDS.items()],
        "limit_at": AT_LIMIT,
    }


def limits_pages(kit: Kit) -> LimitPages:
    ctx = kit.ctx
    action_done = kit.action_done
    blocking = kit.blocking

    def find(email: str, name: str) -> tuple[Subject, str]:
        """The subject a form names, if it is this person's, and what to call it."""
        kind, _, one = name.partition(":")
        if kind == "app" and ctx.mcp_oauth is not None:
            for grant in ctx.mcp_oauth.list_grants(email):
                if grant.id == one:
                    return Subject(email, kind, one, marked=grant.limits_saved), grant.client_name
        if kind == "peer" and ctx.mailbox is not None and one in ctx.mailbox.active_peers(email):
            return Subject(email, kind, one, marked=one in ctx.mailbox.people_limited(email)), one
        raise LimitError("not_found", "Choose who the limit is for.", field="limit-subject")

    def chosen(form: Mapping[str, str], subject: Subject) -> dict[str, Any]:
        amounts: dict[str, int | None] = {}
        for kind in COUNTED:
            raw = (form.get(kind) or "").strip().replace(",", "")
            if not raw:
                continue
            if not _NUMBER.fullmatch(raw):
                raise LimitError("invalid_input", "Use a whole number of 1 or more.", field=kind)
            amounts[kind] = int(raw) * (MB if kind == BYTES else 1)
        if subject.kind == "peer" and MESSAGES in amounts:
            raise LimitError("invalid_input", "Messages are for assistants only.", field=MESSAGES)
        ends = ENDS.get(form.get("ends") or "")
        if ends is None:
            raise LimitError("invalid_input", "Choose when it ends.", field="ends")
        if not amounts and ends[1] is None:
            raise LimitError("invalid_input", "Fill in at least one.", field=READS)
        return {**amounts, "lasts": ends[1], "at_limit": form.get("at_limit") or ASK}

    async def act(request: Request, form: dict[str, str], back: str, change: Any) -> Response:
        """Run `change(subject, who)`: it answers what to say, and whether it did anything."""
        email = str(request.session.get("owner") or "")

        def run() -> tuple[str, bool]:
            if ctx.limits is None:
                raise LimitError("not_found", "Limits are not set up on this server.")
            subject, who = find(email, form.get("subject") or "")
            said: tuple[str, bool] = change(subject, who)
            return said

        try:
            said, changed = await blocking(run)
        except LimitError as exc:
            field = str(exc.details.get("field") or "")
            if field and not field.startswith("limit-"):
                field = f"limit-{field}"
            return action_done(
                request, "error", exc.message, back, changed=False, field=field or None
            )
        return action_done(request, "ok", said, back, changed=changed)

    async def limits_set(request: Request, form: dict[str, str]) -> Response:
        def change(subject: Subject, who: str) -> tuple[str, bool]:
            assert ctx.limits is not None
            limit = ctx.limits.set(subject, **chosen(form, subject))
            return f"Saved. {who}: {text(limit)}", True

        return await act(request, form, BACK, change)

    async def limits_clear(request: Request, form: dict[str, str]) -> Response:
        def change(subject: Subject, who: str) -> tuple[str, bool]:
            assert ctx.limits is not None
            ctx.limits.clear(subject)
            return f"Removed the limit of {who}.", True

        return await act(request, form, BACK, change)

    def back_to(form: Mapping[str, str]) -> str:
        return INBOX if form.get("next") == INBOX else BACK

    async def limits_more(request: Request, form: dict[str, str]) -> Response:
        def change(subject: Subject, who: str) -> tuple[str, bool]:
            assert ctx.limits is not None
            limit = ctx.limits.allow_more(subject, form.get("period") or "")
            if limit is None:
                return "That was already decided.", False
            return f"Allowed. {who}: {text(limit)}", True

        return await act(request, form, back_to(form), change)

    async def limits_stop(request: Request, form: dict[str, str]) -> Response:
        def change(subject: Subject, who: str) -> tuple[str, bool]:
            assert ctx.limits is not None
            limit = ctx.limits.stop(subject, form.get("period") or "")
            if limit is None:
                return "That was already decided.", False
            return f"Stopped. {who} gets no more until you change the limit.", True

        return await act(request, form, back_to(form), change)

    return LimitPages(limits_set, limits_clear, limits_more, limits_stop)
