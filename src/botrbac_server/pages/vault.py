"""Vault: the items a person stores for their assistants (item_vault.py).

The page lists each item by name and description and never shows a value: not after
saving, not in an error, not in the log. A value can only be replaced or deleted.
"""

from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..apikeys import shape
from ..audit import audit_owner
from ..item_vault import (
    MAX_DESCRIPTION,
    MAX_ITEMS,
    MAX_NAME,
    MAX_READS_LIMIT,
    MAX_VALUE_BYTES,
    READS_PER_HOUR,
    VaultError,
    VaultItem,
    clean_readers,
    expiry_for,
    reads_limit,
    terminal_reader,
)
from .keys import key_users
from .kit import FormHandler, Handler, Kit

BACK = "/files?tab=vault"

# What the log says about a request that was refused.
REFUSED_WORDS = {
    "paused": "refused: the item is paused",
    "expired": "refused: the item had ended",
    "used_up": "refused: its reads were used up",
    "too_many_reads": "refused: too many reads in an hour",
    "unreadable": "failed: the stored value could not be read",
    "not_allowed": "refused: you haven’t turned this item on for it",
    "outside_hours": "refused: outside the hours you set",
    "role": "refused: the computer’s role doesn’t allow the Vault",
    "use_only": "refused: this key is used for API calls, never read",
}
STATE_WORDS = {
    "on": "Available",
    "paused": "Paused",
    "expired": "Ended",
    "used_up": "Used up",
    "erased": "Erased",
}


@dataclass(frozen=True)
class VaultPages:
    vault_files: Handler
    vault_add: FormHandler
    vault_replace: FormHandler
    vault_act: FormHandler


def vault_pages(kit: Kit) -> VaultPages:
    ctx = kit.ctx
    render = kit.render
    flash = kit.flash
    refused = kit.refused
    blocking = kit.blocking

    def done(request: Request, kind: str, message: str, field: str = "") -> Response:
        flash(request, kind, message, field)
        return RedirectResponse(BACK, status_code=303)

    def missing(request: Request) -> Response:
        return refused(request, 404, "The Vault is not set up on this server.")

    async def vault_files(request: Request) -> Response:
        email = str(request.session.get("owner") or "")

        def gather() -> dict[str, Any]:
            items = ctx.item_vault.items()
            apps: list[dict[str, Any]] = (
                [{"id": g.id, "name": g.client_name} for g in ctx.mcp_oauth.list_grants(email)]
                if ctx.mcp_oauth is not None
                else []
            )
            if ctx.terminal is not None:
                # The person's computers (Bot RBAC Terminal): an agent on one reads an
                # item only when the computer is chosen for it here.
                apps += [
                    {
                        "id": terminal_reader(t.id),
                        "name": f"{t.name or 'Computer'} (computer)",
                        "computer": True,
                    }
                    for t in ctx.terminal.terminals.for_person(email)
                ]
            names = {a["id"]: a["name"] for a in apps}

            def agents_of(item: VaultItem) -> list[dict[str, str]]:
                """Single agents of a connection many share, which saved the item."""
                return [
                    {"id": r, "name": f"One agent of {names[r.partition('#')[0]]}"}
                    for r in item.readers or []
                    if "#" in r and r.partition("#")[0] in names
                ]

            rows = [
                {
                    "item": item,
                    # Who may read it, in words: None when every app with Vault on may.
                    "reader_names": None
                    if item.readers is None
                    else [names[r] for r in item.readers if r in names]
                    + [a["name"] for a in agents_of(item)],
                    "agents": agents_of(item),
                    "state": item.state(),
                    "state_words": STATE_WORDS.get(item.state(), item.state()),
                    "erased_why": STATE_WORDS.get(item.erased or "", ""),
                }
                for item in items
            ]
            log = [
                {
                    **row,
                    "outcome": "Read it"
                    if row.get("decision") == "allow"
                    else "Saved it"
                    if row.get("decision") == "save"
                    else REFUSED_WORDS.get(str(row.get("reason")), "refused"),
                }
                for row in ctx.item_vault.log(100)
            ]
            return {"rows": rows, "log": log, "apps": apps}

        def with_keys(data: dict[str, Any]) -> dict[str, Any]:
            """For each API key among the items: where it is sent, and what is waiting."""
            for row in data["rows"]:
                key = ctx.keys.get(row["item"].id) if row["item"].api is not None else None
                if key is None:
                    continue
                endpoints = ctx.keys.endpoints(key.id)
                row["key"] = key
                row["users"] = key_users(ctx, email, key.readers)
                row["calls_today"] = ctx.keys.calls_today(key.id)
                row["found"] = sum(1 for e in endpoints if e.status == "active")
                row["asked"] = sum(1 for e in endpoints if e.status == "pending")
            return data

        data = await blocking(gather)
        if ctx.keys is not None:
            data = await blocking(with_keys, data)
        return render(
            request,
            "vault.html",
            keys_offered=ctx.keys is not None,
            auth_choices=shape.AUTH_CHOICES,
            default_cap=ctx.keys.default_daily_cap if ctx.keys is not None else 0,
            max_kb=MAX_VALUE_BYTES // 1024,
            max_items=MAX_ITEMS,
            max_name=MAX_NAME,
            max_description=MAX_DESCRIPTION,
            max_reads=MAX_READS_LIMIT,
            reads_per_hour=READS_PER_HOUR,
            **data,
        )

    async def value_from(request: Request, form: dict[str, str]) -> dict[str, Any]:
        """The value a form carries: what was typed, or the chosen file. A textarea
        sends line ends as CR LF; a key pasted with them would no longer be the key."""
        upload = (await request.form()).get("file")
        if upload is not None and not isinstance(upload, str) and upload.filename:
            data = await upload.read(MAX_VALUE_BYTES + 1)
            return {
                "data": data,
                "filename": upload.filename,
                "mime": upload.content_type or "",
                "text": form.get("value") or None,
            }
        text = (form.get("value") or "").replace("\r\n", "\n").strip()
        return {"text": text or None}

    def limits(form: dict[str, str]) -> dict[str, Any]:
        return {
            "expires_at": expiry_for(form.get("keep_for") or ""),
            "max_reads": reads_limit(form.get("max_reads")),
        }

    async def chosen_readers(request: Request, form: dict[str, str]) -> list[str] | None:
        """Who may read a new item, as the form says. None: every assistant with Vault on.
        Ticking a name narrows it to that name, whichever choice above the names is on."""
        ticked = [str(v) for v in (await request.form()).getlist("reader") if isinstance(v, str)]
        return clean_readers(ticked) if ticked or form.get("who") == "chosen" else None

    async def vault_add(request: Request, form: dict[str, str]) -> Response:
        if ctx.item_vault is None:
            return missing(request)
        if form.get("use") == "api":
            return await key_add(request, form)
        try:
            value = await value_from(request, form)
            readers = await chosen_readers(request, form)
            item = await blocking(
                lambda: ctx.item_vault.add(
                    form.get("name") or "",
                    form.get("description") or "",
                    readers=readers,
                    **value,
                    **limits(form),
                )
            )
        except VaultError as exc:
            return done(request, "error", exc.message, exc.field)
        audit_owner("vault_add", item=item.id, name=item.name)
        return done(
            request,
            "ok",
            f"Saved {item.name}. Its value won’t be shown again. Turn Vault on for each "
            "assistant that should use it, under Connections.",
        )

    async def key_add(request: Request, form: dict[str, str]) -> Response:
        """An API key that assistants use and never read: an item with a base URL."""
        if ctx.keys is None:
            return done(request, "error", "Using a key for API calls isn’t turned on here.")
        value = await value_from(request, form)
        if value.get("data") is not None or form.get("max_reads"):
            return done(
                request,
                "error",
                "An API key for calls is typed as the value, and has no number of reads: "
                "it is never read.",
            )
        try:
            expires_at = expiry_for(form.get("keep_for") or "")
            readers = await chosen_readers(request, form)
            key = await blocking(
                lambda: ctx.keys.add(
                    form.get("name") or "",
                    form.get("description") or "",
                    form.get("base_url") or "",
                    value.get("text") or "",
                    form.get("auth") or shape.BEARER,
                    expires_at=expires_at,
                    readers=readers,
                )
            )
        except VaultError as exc:
            return done(request, "error", exc.message, exc.field)
        except shape.ShapeError as exc:
            return done(request, "error", str(exc), exc.field)
        audit_owner("vault_add", item=key.id, name=key.name, host=key.host)
        flash(
            request,
            "ok",
            f"Saved {key.name}. No assistant can read it. It takes read calls to "
            f"{key.base_url} only, until you change that here. Turn Keys on for each "
            "assistant that should use it, under Connections.",
        )
        return RedirectResponse(f"/keys/{key.id}", status_code=303)

    async def vault_replace(request: Request, form: dict[str, str]) -> Response:
        if ctx.item_vault is None:
            return missing(request)
        item_id = request.path_params.get("item_id", "")
        try:
            value = await value_from(request, form)
            item = await blocking(
                lambda: ctx.item_vault.replace_value(item_id, **value, **limits(form))
            )
        except VaultError as exc:
            return done(
                request, "error", exc.message, f"{exc.field}-{item_id}" if exc.field else ""
            )
        audit_owner("vault_replace", item=item.id, name=item.name, version=str(item.version))
        return done(request, "ok", f"Saved a new value for {item.name} (version {item.version}).")

    async def vault_act(request: Request, form: dict[str, str]) -> Response:
        if ctx.item_vault is None:
            return missing(request)
        item_id = request.path_params.get("item_id", "")
        action = request.path_params.get("action", "")
        vault = ctx.item_vault
        try:
            if action == "delete":
                gone = await blocking(vault.delete, item_id)
                if gone is None:
                    return done(request, "ok", "That item was already deleted.")
                if gone.api is not None and ctx.keys is not None:
                    # An API key: its limits, endpoints and notes go with it.
                    await blocking(ctx.keys.forget, gone.id)
                audit_owner("vault_delete", item=gone.id, name=gone.name)
                return done(request, "ok", f"Deleted {gone.name} and its value.")
            if action in ("pause", "resume"):
                item = await blocking(vault.set_paused, item_id, action == "pause")
                audit_owner(f"vault_{action}", item=item.id, name=item.name)
                return done(
                    request,
                    "ok",
                    f"Paused {item.name}. Assistants can’t see it, read it or use it."
                    if action == "pause"
                    else f"{item.name} is available to your assistants again.",
                )
            if action == "readers":
                full = await request.form()
                chosen = [str(v) for v in full.getlist("reader") if isinstance(v, str)]
                before = await blocking(vault.get, item_id)
                # Nothing was ticked while every assistant could read it, so a tick is new:
                # the person means that one, even with "Every assistant" still chosen.
                narrows = bool(chosen) and before is not None and before.readers is None
                everyone = form.get("who") == "all" and not narrows
                item = await blocking(vault.set_readers, item_id, None if everyone else chosen)
                audit_owner("vault_readers", item=item.id, name=item.name)
                return done(
                    request,
                    "ok",
                    f"Every assistant with {'Keys' if item.api else 'Vault'} on can "
                    f"{'use' if item.api else 'read'} {item.name}."
                    if everyone
                    else f"Saved which assistants can {'use' if item.api else 'read'} {item.name}.",
                )
            if action == "describe":
                item = await blocking(vault.describe, item_id, form.get("description") or "")
                audit_owner("vault_describe", item=item.id, name=item.name)
                return done(request, "ok", f"Saved the description of {item.name}.")
        except VaultError as exc:
            return done(request, "error", exc.message)
        return refused(request, 404, "Unknown action.")

    return VaultPages(
        vault_files=vault_files,
        vault_add=vault_add,
        vault_replace=vault_replace,
        vault_act=vault_act,
    )
