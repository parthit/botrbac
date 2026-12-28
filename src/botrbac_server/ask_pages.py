"""Dashboard pages for Ask (asks.py): where a person checks what their assistant wrote for
someone else, and decides on a question they were asked. With the same session, CSRF and
same-origin checks as every other form, these are the only way anything is sent."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import anyio
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from .asks import MAX_ANSWER_BYTES, MAX_QUESTION_BYTES, AskError, Asks
from .audit import audit_owner

Handler = Callable[[Request], Awaitable[Response]]
FormHandler = Callable[[Request, dict[str, str]], Awaitable[Response]]
PEOPLE = "/sharing?tab=people"


@dataclass(frozen=True)
class AskKit:
    owner_only: Callable[[Handler], Handler]
    csrf_protected: Callable[[FormHandler], Handler]
    render: Callable[..., Response]
    flash: Callable[[Request, str, str], None]
    # The person's Allowed list: item id to its entry.
    allowed: Callable[[], dict[str, Any]]


async def _run(fn: Callable[..., Any], *args: Any) -> Any:
    return await anyio.to_thread.run_sync(lambda: fn(*args))


def _me(request: Request) -> str:
    return str(request.session.get("owner") or "")


def ask_routes(asks: Asks, kit: AskKit) -> list[Route]:
    def missing(request: Request) -> Response:
        return kit.render(
            request,
            "error.html",
            404,
            title="Question not found",
            message="It expired, or the pairing or Ask was turned off.",
            actions=[{"label": "Inbox", "href": "/inbox", "primary": True}],
        )

    def choices(email: str) -> list[dict[str, Any]]:
        allowed = kit.allowed()
        return [
            {
                "slug": c.slug,
                "name": c.name,
                # One taken off the Allowed list no longer counts.
                "files": [allowed[i].name or i for i in c.items if i in allowed],
                "apps": c.apps,
            }
            for c in asks.lists(email)
        ]

    async def show(
        request: Request, typed: str | None = None, error: str = "", status: int = 200
    ) -> Response:
        email = _me(request)
        ask = await _run(asks.view, email, request.path_params["ask_id"])
        if ask is None:
            return missing(request)
        deciding = ask["asked_you"] and ask["status"] in ("asked", "approved", "drafted")
        return kit.render(
            request,
            "ask.html",
            status,
            ask=ask,
            typed=typed,
            error=error,
            deciding=deciding,
            lists=await _run(choices, email) if deciding and ask["status"] != "drafted" else [],
            limits={"question": MAX_QUESTION_BYTES, "answer": MAX_ANSWER_BYTES},
        )

    async def page(request: Request) -> Response:
        return await show(request)

    async def act(request: Request, form: dict[str, str]) -> Response:
        email, ask_id = _me(request), request.path_params["ask_id"]
        action = request.path_params["action"]
        typed = form.get("text")
        to_inbox = False
        try:
            if action == "send":
                row = await _run(asks.send, email, ask_id, typed)
                done = f"Question sent to {row['to']}."
            elif action == "drop":
                await _run(asks.drop, email, ask_id)
                done, to_inbox = "Deleted. Nothing was sent.", True
            elif action == "approve":
                chosen = await _run(asks.approve, email, ask_id, form.get("list") or "")
                done = f"Approved for {chosen.name}. Now ask that assistant to answer it."
            elif action == "answer":
                row = await _run(asks.answer, email, ask_id, typed)
                done = f"Answer sent to {row['from']}."
            elif action == "decline":
                row = await _run(asks.decline, email, ask_id)
                done = f"Declined. {row['from']} sees only that."
            else:
                return missing(request)
        except AskError as exc:
            if exc.code == "not_found":
                return missing(request)
            # Shown again with what they typed, so nothing written is lost.
            return await show(request, typed, exc.message, 400)
        kit.flash(request, "ok", done)
        return RedirectResponse("/inbox" if to_inbox else f"/asks/{quote(ask_id)}", 303)

    async def switch(request: Request, form: dict[str, str]) -> Response:
        on = form.get("on") == "1"
        try:
            person = await _run(asks.set_switch, _me(request), form.get("link") or "", on)
        except AskError as exc:
            kit.flash(request, "error", exc.message)
        else:
            audit_owner("ask_switch", person=person, mode="on" if on else "off")
            kit.flash(request, "ok", f"Ask is {'on' if on else 'off'} for {person}.")
        return RedirectResponse(PEOPLE, status_code=303)

    return [
        Route("/asks/switch", kit.csrf_protected(switch), methods=["POST"]),
        Route("/asks/{ask_id}", kit.owner_only(page), methods=["GET"]),
        Route("/asks/{ask_id}/{action}", kit.csrf_protected(act), methods=["POST"]),
    ]
