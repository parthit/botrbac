"""The page where a person answers a blocked call's request (approvals.py). The only place
"add to role" takes effect: signed in, with the same CSRF and same-origin checks as every
other form."""

from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import anyio.to_thread
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from ..audit import audit_owner
from ..auth import current_actor
from . import present
from .approvals import CommandRequest, RequestError
from .roles import RoleError

if TYPE_CHECKING:
    from .feature import Kit, TerminalFeature


async def _run(fn: Any, *args: Any) -> Any:
    return await anyio.to_thread.run_sync(lambda: fn(*args))


def _me() -> str:
    email = current_actor.get()
    assert email, "owner_only sets the actor"
    return email


def approval_routes(feature: "TerminalFeature", kit: "Kit") -> list[Route]:
    asked_about = feature.requests

    def missing(request: Request) -> Response:
        return kit.render(
            request,
            "error.html",
            404,
            title="Request not found",
            message="It is more than a week old, or it belongs to another account.",
            actions=[{"label": "Inbox", "href": "/inbox", "primary": True}],
        )

    async def page(request: Request) -> Response:
        email = _me()
        found = await _run(asked_about.get, email, request.path_params["request_id"])
        if found is None:
            return missing(request)
        open_ = not found.answer and not asked_about.expired(found)
        return kit.render(
            request,
            "terminal_request.html",
            asked=found,
            open=open_,
            plan=await _run(asked_about.plan, email, found) if open_ else None,
            command=await _run(feature.request_command, found),
            agent=present.agent_name(found.agent),
        )

    async def act(request: Request, form: Any) -> Response:
        email, request_id = _me(), request.path_params["request_id"]
        action = request.path_params["action"]
        here = f"/terminal/requests/{quote(request_id)}"

        def work() -> tuple[CommandRequest, str]:
            if action == "role":
                done = asked_about.add_to_role(email, request_id, str(form.get("mark") or ""))
                audit_owner(
                    "command_role",
                    computer=done.terminal,
                    tool=done.tool,
                    role=done.role_name,
                    added=", ".join(done.added),
                )
                return done, f"{done.role_name} now allows it. The agent can go on."
            done = asked_about.answer(email, request_id, action, "site")
            audit_owner(f"command_{action}", computer=done.terminal, tool=done.tool, via="site")
            if action == "once":
                return done, "Allowed, just this time. The agent can make the call once."
            return done, "Denied. The call stays blocked."

        if action not in ("once", "role", "no"):
            return missing(request)
        try:
            _done, message = await _run(work)
        except (RequestError, RoleError) as exc:
            if getattr(exc, "code", "") == "not_found":
                return missing(request)
            kit.flash(request, "error", str(exc))
        else:
            kit.flash(request, "ok", message)
        return RedirectResponse(here, status_code=303)

    return [
        Route("/terminal/requests/{request_id}", kit.owner_only(page), methods=["GET"]),
        Route(
            "/terminal/requests/{request_id}/{action}", kit.csrf_protected(act), methods=["POST"]
        ),
    ]
